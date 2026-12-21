"""
Receivers that keep criteria groups in step with deleted criteria and archived ObjectTags, tags, and taxonomies.

Two deletes that happen outside the CBE API can leave a group with nothing under it:

- Deleting an unlocked ``ObjectTag``, which is what happens when Studio deletes a subsection or
  ``tag_object()`` removes a tag, cascades to the criteria on it.
- Deleting a ``CourseRun`` cascades to its course-level groups.

The receivers walk up from the emptied group and delete or archive each group the same way
``delete_or_archive_competency_criterion()`` does.

A locked ``ObjectTag`` is archived instead of deleted, so no criterion is deleted and no delete receiver here
runs. The tagging app sends ``object_tags_archived`` for it, and a receiver archives the criteria that still use
that ``ObjectTag``, then walks up from their groups as for a delete.

Archiving a ``Tag`` or a ``Taxonomy`` removes nothing, so the rules of an archived competency stay in place. The
tagging app sends ``tags_archived`` or ``taxonomies_archived`` for it, and a receiver archives the whole criteria
tree of each competency affected.

A criterion deleted for any other reason is handled by whoever deleted it.
"""
import logging
from collections.abc import Callable

from django.db import OperationalError, transaction
from django.db.models import Count, Model, QuerySet
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from openedx_catalog.models_api import CourseRun
from openedx_tagging.models import ObjectTag, Tag, Taxonomy
from openedx_tagging.signals import object_tags_archived, tags_archived, taxonomies_archived

from .api import (
    _archive_competency_criteria_subtree,
    _archive_or_delete_unused_object_tags,
    _cascade_remove_from_group,
    _competency_criteria_trees_of_tags,
    _write_criterion_archived,
)
from .models import CompetencyCriteriaGroup, CompetencyCriterion

log = logging.getLogger(__name__)

# How many competencies' criteria trees one savepoint archives when a tag or taxonomy archive affects several.
# A larger batch runs fewer queries, but it holds more Tag row locks at once and loses more work when one competency
# in it fails. 100 was measured with up to ten criteria for each competency and is not tuned beyond that.
TREE_ARCHIVE_BATCH_SIZE = 100

# How many criteria the competencies of one batch may have between them. Several statements of a batch send one IN
# list with an id for each criterion, group or ObjectTag in the batch, and a competency's number of criteria has no
# limit (ADR 0002 Decision 2). So a batch is closed before a competency that would take it past this many criteria,
# and a competency with more than that is archived on its own. A batch of 1,000 criteria is the largest that was
# measured, and the limit is not tuned beyond that. The count is read before the locks are taken, so criteria
# created after it can take a batch past the limit.
TREE_ARCHIVE_BATCH_CRITERIA_LIMIT = 1000


def _is_delete_of(origin: object, model: type[Model]) -> bool:
    """
    Return whether a delete started from an instance of ``model`` or from a queryset of it.

    ``origin`` is the ``origin`` argument Django passes to delete signal receivers. The check queries nothing.
    """
    if isinstance(origin, QuerySet):
        return origin.model is model
    return isinstance(origin, model)


def _delete_or_archive_emptied_groups_upward_from(
    group_id: int, trigger: str, archived_object_tag_ids: set[int] | None = None
) -> None:
    """
    Walk up from ``group_id``, deleting or archiving each group left with no live children.

    When ``archived_object_tag_ids`` is given, the live criteria in the group that use those ObjectTags are archived
    first, under the same lock and in the same savepoint as the walk, so a failure leaves them live.

    Does nothing if the group is already gone.
    Any failure other than a database ``OperationalError`` is logged and swallowed.
    """
    groups = CompetencyCriteriaGroup.objects.select_related("parent__parent")
    group = groups.filter(pk=group_id).first()
    if group is None:
        return
    try:
        with transaction.atomic():
            # The Tag row lock closes two races: a rule created into a group this cleanup is deleting, and two
            # cleanups that each see the other's group and stop, leaving an empty group behind. No constraint can
            # express "this group has no children". CBE writers lock the Tag first, but here the delete or archive
            # already holds ObjectTag or CourseRun rows, and one of them locks a Tag per competency it touches. So
            # this can deadlock with a CBE writer or with another delete: the database fails one side with an
            # OperationalError (MySQL 1213) and no data is corrupted.
            if Tag.objects.select_for_update().filter(pk=group.tag_id).first() is None:
                return
            # Re-read under the lock: a concurrent cleanup may have removed or changed the lineage.
            group = groups.filter(pk=group_id).first()
            if group is None:
                return
            if archived_object_tag_ids:
                live_criteria = CompetencyCriterion.objects.filter(
                    group_id=group.pk, object_tag_id__in=archived_object_tag_ids, archived=False
                )
                for criterion in live_criteria:
                    _write_criterion_archived(criterion, None)
            _cascade_remove_from_group(group, None)
    except OperationalError:
        # Any OperationalError, such as a deadlock or a lock wait timeout, can leave the surrounding transaction
        # unusable, so swallowing it would only move the error to the next statement.
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        # A failure here must not roll back the delete or archive that triggered the signal. The savepoint undoes
        # any partial work, so the groups are left as they were.
        log.warning(
            "Group cleanup failed after %s; CompetencyCriteriaGroup left in place: %s",
            trigger,
            group_id,
            exc_info=True,
        )


def _archive_criteria_tree(root_id: int, tag_id: int, trigger: str) -> None:
    """
    Archive the whole criteria tree of the competency ``tag_id``.

    Runs in its own savepoint under the competency's ``Tag`` row lock, so a failure undoes only this competency.
    The root group is read by tag under the lock, so a tree created for the tag since the receiver's read is
    archived, as it is in a batch. ``root_id`` is the root group the receiver read before the lock. It only names
    the group in the failure log when the failure comes before the root is read.
    Does nothing if the tag or its root group is gone by then.
    Any failure other than a database ``OperationalError`` is logged and swallowed.
    """
    groups = CompetencyCriteriaGroup.objects
    root_id_left_in_place = root_id
    try:
        with transaction.atomic():
            # Two races, which no constraint can prevent, because a constraint can't compare a criterion with the
            # state of the groups above it in other rows, or limit how often a row is archived:
            # - A concurrent archive of the same tree. Without the lock both archives would read the same rows as
            #   unarchived and each write them, adding duplicate history rows.
            # - A concurrent create of a criterion in the tree. Without the lock it could commit after this reads
            #   the subtree, leaving an unarchived criterion under archived groups. With it, the create either
            #   commits first and is archived here, or waits, finds the root archived and reactivates it. So for a
            #   course with no course-level group, it still creates a live rule under the archived tag.
            # Lock order: CBE writers lock the Tag before any other row. For tags_archived, the archive's UPDATE
            # already holds this Tag row's lock, so taking it again waits for nothing. For taxonomies_archived, the
            # archive already holds the Taxonomy row and takes the Tags after it, one per competency in tag_id
            # order. A create locks its Tag and then inserts an ObjectTag, whose foreign key needs the Taxonomy row,
            # so the two can deadlock: the database fails one side with an OperationalError (MySQL 1213) and no data
            # is corrupted. Either way, the ObjectTags are locked after the Tag, as CBE writers do.
            Tag.objects.select_for_update().filter(pk=tag_id).first()
            # Read by tag under the lock, not by the id the receiver read: a competency with no root by now has
            # nothing to archive, and a tree created for the tag since the receiver's read is archived, as it is in
            # a batch. The unique constraint on scope_code allows at most one root group for a tag.
            root = groups.filter(tag_id=tag_id, parent__isnull=True).first()
            if root is None:
                return
            root_id_left_in_place = root.pk
            tree_group_ids, criteria = _competency_criteria_trees_of_tags([root.tag_id])
            _archive_competency_criteria_subtree(root, tree_group_ids, criteria, None)
    except OperationalError:
        # Any OperationalError, such as a deadlock or a lock wait timeout, can leave the surrounding transaction
        # unusable, so swallowing it would only move the error to the next statement.
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        # A failure here must not roll back the archive that triggered the signal, or stop the other competencies.
        # The savepoint undoes any partial work, so this competency's groups are left as they were.
        log.warning(
            "Group cleanup failed after %s; CompetencyCriteriaGroup left in place: %s",
            trigger,
            root_id_left_in_place,
            exc_info=True,
        )


def _try_to_archive_criteria_trees_together(
    root_groups_of_archived_competencies: list[CompetencyCriteriaGroup],
) -> bool:
    """
    Archive the whole criteria trees of several competencies in one savepoint, and return whether that worked.

    ``root_groups_of_archived_competencies`` holds the root group of each competency, in ``tag_id`` order. The
    groups were read before any lock was taken, so only their tag ids are used: under the locks, the trees are read
    again by tag. A competency whose tree is gone by then has nothing to archive, and a tree created for one of the
    tags since then is archived. The trees are read and written together, so the cost does not grow with the number
    of competencies.

    Returns False when anything other than a database ``OperationalError`` fails. The savepoint has then undone
    every competency, and the caller archives them one at a time to find the one that fails.
    A database ``OperationalError`` is not swallowed: it fails the archive that triggered the receiver.
    """
    tag_ids = [root_group.tag_id for root_group in root_groups_of_archived_competencies]
    try:
        with transaction.atomic():
            # The Tag row locks close two races for every competency in the batch, as _archive_criteria_tree() does for
            # one: a concurrent archive of the same tree, which would write each row again and add duplicate history
            # rows, and a concurrent create of a criterion in it, which could commit after the trees are read and leave
            # a live criterion under archived groups. No constraint can prevent either, because a constraint can't
            # compare a criterion with the state of the groups above it in other rows, or limit how often a row is
            # archived. Lock order: Tags first, then ObjectTags, both in primary key order. The trees are read between
            # the two. For taxonomies_archived, a delete holding one of those ObjectTags therefore has longer to
            # deadlock with a batch than with one competency. For tags_archived, the archive's UPDATE already holds
            # every Tag row lock, and a batch reaches the ObjectTags sooner than archiving the competencies one at a
            # time does.
            list(Tag.objects.select_for_update().filter(pk__in=tag_ids).order_by("pk").values_list("pk", flat=True))
            # Read by tag under the locks, not from the roots given. A concurrent writer may have removed a root
            # since the receiver read it, or created a new tree for one of these tags, and that tree is archived too.
            tree_group_ids, criteria = _competency_criteria_trees_of_tags(tag_ids)
            _archive_competency_criteria_subtree(None, tree_group_ids, criteria, None)
    except OperationalError:
        # Any OperationalError, such as a deadlock or a lock wait timeout, can leave the surrounding transaction
        # unusable, so swallowing it would only move the error to the next statement.
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        # Not a warning: nothing is left undone yet. The caller archives each competency on its own, and the one
        # that fails is logged then.
        log.info(
            "Archiving %s criteria trees together failed; archiving them one at a time",
            len(root_groups_of_archived_competencies),
            exc_info=True,
        )
        return False
    return True


def _split_into_batches(
    root_groups_and_criteria_counts: list[tuple[CompetencyCriteriaGroup, int]],
) -> list[list[CompetencyCriteriaGroup]]:
    """
    Split root groups into batches of competencies, keeping the order given.

    Each item is a root group and the number of criteria in its competency's tree. A batch is closed when it holds
    ``TREE_ARCHIVE_BATCH_SIZE`` competencies, or when it is not empty and adding the next competency would take
    its criteria past ``TREE_ARCHIVE_BATCH_CRITERIA_LIMIT``. A competency with more criteria than that limit is
    therefore the only one in its batch.
    """
    batches: list[list[CompetencyCriteriaGroup]] = []
    batch: list[CompetencyCriteriaGroup] = []
    criteria_count_of_batch = 0
    for root_group, criteria_count in root_groups_and_criteria_counts:
        batch_is_full = len(batch) >= TREE_ARCHIVE_BATCH_SIZE
        competency_would_pass_criteria_limit = (
            bool(batch) and criteria_count_of_batch + criteria_count > TREE_ARCHIVE_BATCH_CRITERIA_LIMIT
        )
        if batch_is_full or competency_would_pass_criteria_limit:
            batches.append(batch)
            batch = []
            criteria_count_of_batch = 0
        batch.append(root_group)
        criteria_count_of_batch += criteria_count
    if batch:
        batches.append(batch)
    return batches


def _archive_criteria_trees(roots: QuerySet, trigger_for: Callable[[int, int | None], str]) -> None:
    """
    Archive the whole criteria tree of each competency whose root group is in ``roots``, in ``tag_id`` order.

    The competencies are archived in batches of at most ``TREE_ARCHIVE_BATCH_SIZE`` competencies and
    ``TREE_ARCHIVE_BATCH_CRITERIA_LIMIT`` criteria; a competency with more criteria than that is a batch of its
    own. Each batch is archived in one savepoint, under the ``Tag`` row locks of its competencies. When a batch
    fails, each of its competencies is archived in its own savepoint, so that a failure undoes only the competency
    that failed. A single competency is always archived in its own savepoint. A database ``OperationalError`` is
    not swallowed in either case.

    Every live group and criterion is archived and none is deleted, including a group with no learner progress,
    so an administrator's tag removal never loses an authored rule. The ObjectTags that only the archived
    criteria use are archived too, as ADR 0003 Decision 3 requires. They are locked against deletion first, so
    the delete that follows archives them. A group or criterion that is already archived is not written again.

    Archiving those ObjectTags sends ``object_tags_archived`` while this receiver is still running. The receiver of
    that signal finds no live criterion on them and does nothing.

    ``trigger_for`` maps a ``(tag_id, taxonomy_id)`` pair to the trigger text that goes in the failure log.
    """
    # Counts every criterion of every group of the competency's tag, archived ones included, because the batch's
    # IN lists hold the ObjectTags and the groups of archived criteria too.
    annotated_roots = roots.select_related("tag").annotate(
        criteria_count=Count("tag__competency_criteria_groups__criteria")
    )
    root_groups_and_criteria_counts = [
        (root_group, root_group.criteria_count) for root_group in annotated_roots.order_by("tag_id")
    ]
    for batch in _split_into_batches(root_groups_and_criteria_counts):
        if len(batch) > 1 and _try_to_archive_criteria_trees_together(batch):
            continue
        for root_group in batch:
            trigger = trigger_for(root_group.tag_id, root_group.tag.taxonomy_id)
            _archive_criteria_tree(root_group.pk, root_group.tag_id, trigger)


@receiver(tags_archived, sender=Tag)
def _archive_criteria_trees_of_archived_tags(tag_ids: list[int], **kwargs) -> None:
    """
    Archive the whole criteria tree of each competency whose tag was just archived.

    The tagging app sends ``tags_archived`` inside the transaction that archived the rows. Ids of tags that are not
    archived are ignored. A competency's tree is the root group of its tag and every group and criterion beneath it.
    """
    roots = CompetencyCriteriaGroup.objects.filter(parent__isnull=True, tag_id__in=tag_ids, tag__archived=True)
    _archive_criteria_trees(roots, lambda tag_id, _taxonomy_id: f"Tag {tag_id} archived")


@receiver(taxonomies_archived, sender=Taxonomy)
def _archive_criteria_trees_of_archived_taxonomies(taxonomy_ids: list[int], **kwargs) -> None:
    """
    Archive the whole criteria tree of each competency whose taxonomy was just archived.

    The tagging app sends ``taxonomies_archived`` inside the transaction that archived the rows. Ids of taxonomies
    that are not archived are ignored. The archive holds the ``Tag`` row lock of every competency in the taxonomy
    until the surrounding transaction ends.
    """
    roots = CompetencyCriteriaGroup.objects.filter(
        parent__isnull=True, tag__taxonomy_id__in=taxonomy_ids, tag__taxonomy__archived=True
    )
    _archive_criteria_trees(roots, lambda _tag_id, taxonomy_id: f"Taxonomy {taxonomy_id} archived")


@receiver(post_delete, sender=CompetencyCriterion)
def _clean_up_groups_after_criterion_deleted_with_object_tag(
    instance: CompetencyCriterion, origin=None, **kwargs
) -> None:
    """
    Clean up the groups above a criterion that was deleted together with its ``ObjectTag``.

    Fires only for an unlocked ``ObjectTag``: deleting a locked one archives it instead, so its criteria are
    never deleted.
    """
    if not _is_delete_of(origin, ObjectTag):
        return
    _delete_or_archive_emptied_groups_upward_from(
        instance.group_id,
        f"CompetencyCriterion {instance.pk} deleted with ObjectTag {instance.object_tag_id}",
    )


@receiver(object_tags_archived, sender=ObjectTag)
def _archive_criteria_and_emptied_groups_of_archived_object_tags(object_tag_ids: list[int], **kwargs) -> None:
    """
    Archive the live criteria that use newly archived ``ObjectTag`` rows, and each group left with no live children.

    The tagging app sends this signal, inside the transaction that archived the ObjectTags, when it removes a
    deletion-locked ``ObjectTag``. The criteria on it survive the removal, so they are archived here. Tagging the
    content again revives the ObjectTag and leaves the criteria archived.

    The live criteria are read before any lock is taken, and the receiver returns when there are none. Each
    group is cleaned up in its own savepoint, under its ``Tag`` row lock, in ``(tag_id, group_id)`` order.
    """
    object_tag_ids_by_group: dict[tuple[int, int], set[int]] = {}
    for tag_id, group_id, object_tag_id in CompetencyCriterion.objects.filter(
        object_tag_id__in=object_tag_ids, object_tag__archived=True, archived=False
    ).values_list("group__tag_id", "group_id", "object_tag_id"):
        object_tag_ids_by_group.setdefault((tag_id, group_id), set()).add(object_tag_id)
    for (_tag_id, group_id), group_object_tag_ids in sorted(object_tag_ids_by_group.items()):
        _delete_or_archive_emptied_groups_upward_from(
            group_id, f"ObjectTags {sorted(group_object_tag_ids)} archived", group_object_tag_ids
        )


@receiver(pre_delete, sender=CompetencyCriteriaGroup)
def _remember_object_tag_ids_before_course_group_deleted(
    instance: CompetencyCriteriaGroup, origin=None, **kwargs
) -> None:
    """Remember which ``ObjectTag`` ids a course-level group's criteria use, before they are deleted."""
    if not _is_delete_of(origin, CourseRun) or instance.course_id is None:
        return
    instance._cleanup_object_tag_ids = set(  # type: ignore[attr-defined]  # pylint: disable=protected-access
        CompetencyCriterion.objects.filter(group__parent_id=instance.pk).values_list("object_tag_id", flat=True)
    )


@receiver(post_delete, sender=CompetencyCriteriaGroup)
def _clean_up_root_and_object_tags_after_course_group_deleted(
    instance: CompetencyCriteriaGroup, origin=None, **kwargs
) -> None:
    """
    Clean up after a course-level group is deleted with its ``CourseRun``.

    Two cleanups run. The root cleanup deletes or archives the root group if nothing live is left under it.
    The object tag cleanup takes the ``ObjectTag`` ids the ``pre_delete`` receiver remembered on the instance
    and archives or deletes each one that no active criterion uses.

    The two cleanups are independent and best-effort. The object tags are cleaned up even when the root
    cleanup fails or finds nothing to do.
    """
    if not _is_delete_of(origin, CourseRun) or instance.course_id is None:
        return
    trigger = f"CompetencyCriteriaGroup {instance.pk} deleted with CourseRun {instance.course_id}"
    if instance.parent_id is not None:
        _delete_or_archive_emptied_groups_upward_from(instance.parent_id, trigger)
    remembered_ids: set[int] = getattr(instance, "_cleanup_object_tag_ids", set())
    try:
        with transaction.atomic():
            # The Tag row lock closes one race: a rule created on an ObjectTag between the still-used check and its
            # delete would have its criterion cascaded away. No constraint can stop that, because a criterion's
            # foreign key to its ObjectTag cascades by design. The root cleanup may already hold this lock; taking
            # it again is harmless.
            # CBE writers lock the Tag, then the ObjectTag, then the criterion. Here the course delete has already
            # deleted the CourseRun, criterion and group rows, so the Tag and then the ObjectTags are locked after
            # them, and not before the criteria as _archive_or_delete_unused_object_tags() asks. This can deadlock
            # with a CBE writer or another delete: the database fails one side with an OperationalError (MySQL 1213)
            # and no data is corrupted.
            Tag.objects.select_for_update().filter(pk=instance.tag_id).first()
            _archive_or_delete_unused_object_tags(remembered_ids)
    except OperationalError:
        # Any OperationalError, such as a deadlock or a lock wait timeout, can leave the surrounding transaction
        # unusable, so swallowing it would only move the error to the next statement.
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        # A failure here must not roll back the course deletion that triggered the signal.
        log.warning(
            "Object tag cleanup failed after %s; ObjectTags left in place: %s",
            trigger,
            sorted(remembered_ids),
            exc_info=True,
        )
