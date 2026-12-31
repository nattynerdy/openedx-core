"""
Receivers that keep criteria groups in step with deleted criteria and archived ObjectTags, tags, and taxonomies.

Two deletes that happen outside the CBE API can leave a group with nothing under it:

- Deleting an unlocked ``ObjectTag``, which is what happens when Studio deletes a subsection or
  ``tag_object()`` removes a tag, cascades to the criteria on it.
- Deleting a ``CourseRun`` cascades to its course-level groups.

The receivers walk up from the emptied group and delete or archive each group the same way
``delete_or_archive_competency_criterion()`` does. That cleanup runs after the delete commits, in a transaction
of its own, so if it fails, the failure is logged and the delete stands.

A locked ``ObjectTag`` is archived instead of deleted, so no criterion is deleted and no delete receiver here
runs. The tagging app sends ``object_tags_archived`` for it, and a receiver archives the criteria that still use
that ``ObjectTag``, then walks up from their groups as for a delete.

Archiving a ``Tag`` or a ``Taxonomy`` removes nothing, so the rules of an archived competency stay in place. The
tagging app sends ``tags_archived`` or ``taxonomies_archived`` for it, and a receiver archives the whole criteria
tree of each competency affected.

The three archive receivers only register their cleanup with ``transaction.on_commit()``. Inside the archive's
transaction, the cleanup would ask for a ``Tag`` row lock while the archive already holds ObjectTag or Taxonomy rows.
CBE writers lock the Tag first, so the two could deadlock and roll the archive back. ``robust=True`` makes Django log
an error that a cleanup doesn't handle itself, so it can't reach the caller of an archive that has already committed.

A criterion deleted for any other reason is handled by whoever deleted it.
"""
import logging
from collections.abc import Callable
from functools import partial

from django.db import transaction
from django.db.models import Model, QuerySet
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from openedx_catalog.models_api import CourseRun
from openedx_tagging.models import ObjectTag, Tag, Taxonomy
from openedx_tagging.signals import object_tags_archived, tags_archived, taxonomies_archived

from .api import (
    _archive_competency_criteria_subtree,
    _archive_or_delete_unused_object_tags,
    _cascade_remove_from_group,
    _competency_criteria_subtree,
    _write_criterion_archived,
)
from .models import CompetencyCriteriaGroup, CompetencyCriterion

log = logging.getLogger(__name__)


def _is_delete_of(origin: object, model: type[Model]) -> bool:
    """
    Return whether a delete started from an instance of ``model`` or from a queryset of it.

    ``origin`` is the ``origin`` argument Django passes to delete signal receivers. The check queries nothing.
    """
    if isinstance(origin, QuerySet):
        return origin.model is model
    return isinstance(origin, model)


def _delete_or_archive_emptied_groups_upward_from(group_id: int, trigger: str) -> None:
    """
    Walk up from ``group_id``, deleting or archiving each group left with no live children.

    Runs after the delete that triggered it has committed, in a transaction of its own. Does nothing if the group
    is already gone. Any failure is logged and leaves the groups as they were.
    """
    try:
        with transaction.atomic():
            tag_id = CompetencyCriteriaGroup.objects.filter(pk=group_id).values_list("tag_id", flat=True).first()
            # The Tag row lock closes two races: a rule created into a group this cleanup is deleting, and two
            # cleanups that each see the other's group and stop, leaving an empty group behind. No constraint can
            # express "this group has no children". It is the first row lock of this transaction, as it is for every
            # CBE authoring writer, so the cleanup waits for those writers and can't deadlock with them.
            if tag_id is None or Tag.objects.select_for_update().filter(pk=tag_id).first() is None:
                return
            # Read under the lock: a concurrent cleanup may have removed or changed the lineage.
            group = CompetencyCriteriaGroup.objects.select_related("parent__parent").filter(pk=group_id).first()
            if group is None:
                return
            _cascade_remove_from_group(group, None)
    except Exception:  # pylint: disable=broad-exception-caught
        # The delete that triggered this has already committed. The transaction above undoes any partial work,
        # so the groups are left as they were.
        log.warning(
            "Group cleanup failed after %s; CompetencyCriteriaGroup left in place: %s",
            trigger,
            group_id,
            exc_info=True,
        )


def _archive_or_delete_object_tags_left_unused(object_tag_ids: set[int], tag_id: int, trigger: str) -> None:
    """
    Archive or delete each of the ``ObjectTag`` ids that no active criterion uses.

    ``tag_id`` is the competency the ids were used for. Runs after the delete that triggered it has committed, in a
    transaction of its own. Any failure is logged and leaves the ObjectTags as they were.
    """
    try:
        with transaction.atomic():
            # The Tag row lock closes one race: a rule created on an ObjectTag between the still-used check and its
            # delete would have its criterion cascaded away. No constraint can stop that, because a criterion's
            # foreign key to its ObjectTag cascades by design. It is the first row lock of this transaction, as it is
            # for every CBE authoring writer, so the cleanup waits for those writers and can't deadlock with them.
            Tag.objects.select_for_update().filter(pk=tag_id).first()
            _archive_or_delete_unused_object_tags(object_tag_ids)
    except Exception:  # pylint: disable=broad-exception-caught
        # The delete that triggered this has already committed. The transaction above undoes any partial work,
        # so the ObjectTags are left as they were.
        log.warning(
            "Object tag cleanup failed after %s; ObjectTags left in place: %s",
            trigger,
            sorted(object_tag_ids),
            exc_info=True,
        )


def _archive_criteria_of_archived_object_tags(object_tag_ids: list[int]) -> None:
    """
    Archive the live criteria on the given archived ObjectTags, one competency at a time, in ``tag_id`` order.

    Runs after the archive that triggered it has committed.
    """
    # Visit every competency of the ObjectTags, even one with no live criterion. A check for live criteria here, before
    # the lock, could miss one that a concurrent create has not committed yet.
    object_tag_ids_by_tag: dict[int, list[int]] = {}
    for tag_id, object_tag_id in (
        ObjectTag.objects.filter(pk__in=object_tag_ids, tag__isnull=False)
        .order_by("tag_id", "pk")
        .values_list("tag_id", "pk")
    ):
        object_tag_ids_by_tag.setdefault(tag_id, []).append(object_tag_id)
    for tag_id, object_tag_ids_of_tag in object_tag_ids_by_tag.items():
        _archive_criteria_and_emptied_groups(tag_id, object_tag_ids_of_tag)


def _archive_criteria_and_emptied_groups(tag_id: int, object_tag_ids: list[int]) -> None:
    """
    Archive the competency's live criteria on ``object_tag_ids``, and each group left with no live children.

    Runs in its own transaction, under the ``Tag`` row lock of the competency ``tag_id``. An ObjectTag that is no
    longer archived is skipped. Any failure is logged and leaves the competency's criteria and groups as they were.
    """
    try:
        with transaction.atomic():
            # The Tag row lock closes two races: a rule created into a group this cleanup is archiving, and two
            # cleanups that each see the other's live criterion and stop, leaving a live group with nothing live
            # under it. No constraint can compare a group with the state of the rows under it. This is the
            # transaction's first row lock, as it is for every CBE writer, so the cleanup waits for those writers.
            Tag.objects.select_for_update().filter(pk=tag_id).first()
            # Lock the ObjectTags in primary key order before writing any criterion, because a grade write locks an
            # ObjectTag before its criteria. No constraint controls the order of row locks.
            archived_object_tag_ids = list(
                ObjectTag.objects.select_for_update()
                .filter(pk__in=object_tag_ids, archived=True)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            live_criteria = list(
                CompetencyCriterion.objects.filter(
                    group__tag_id=tag_id, object_tag_id__in=archived_object_tag_ids, archived=False
                ).order_by("group_id", "pk")
            )
            for criterion in live_criteria:
                _write_criterion_archived(criterion, None)
            for group_id in sorted({criterion.group_id for criterion in live_criteria}):
                # Read for each walk, because the walk before it may have archived groups above this one.
                group = CompetencyCriteriaGroup.objects.select_related("parent__parent").get(pk=group_id)
                _cascade_remove_from_group(group, None)
    except Exception:  # pylint: disable=broad-exception-caught
        # The triggering archive has already committed, and the other competencies still need their cleanup.
        # The transaction above undoes any partial work.
        _log_failed_criteria_cleanup(f"ObjectTags {object_tag_ids} archived", tag_id)


def _archive_criteria_tree(tag_id: int, trigger: str) -> None:
    """
    Archive the whole criteria tree of the competency ``tag_id``.

    Runs in its own transaction, under the competency's ``Tag`` row lock, so a failure undoes only this competency.
    Does nothing if the competency has no root group by then. Any failure is logged and leaves the tree as it was.
    """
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
            # This is the transaction's first row lock, as it is for every CBE writer. The ObjectTags are locked after
            # it.
            Tag.objects.select_for_update().filter(pk=tag_id).first()
            root = CompetencyCriteriaGroup.objects.filter(tag_id=tag_id, parent__isnull=True).first()
            if root is None:
                return
            subtree_ids, criteria = _competency_criteria_subtree(root)
            _archive_competency_criteria_subtree(root, subtree_ids, criteria, None)
    except Exception:  # pylint: disable=broad-exception-caught
        # The triggering archive has already committed, and the other competencies still need their cleanup.
        # The transaction above undoes any partial work.
        _log_failed_criteria_cleanup(trigger, tag_id)


def _log_failed_criteria_cleanup(trigger: str, tag_id: int) -> None:
    """Log the exception being handled as a failed cleanup of the competency ``tag_id``."""
    log.warning(
        "Criteria cleanup failed after %s; criteria and groups left in place for competency Tag %s",
        trigger,
        tag_id,
        exc_info=True,
    )


def _archive_criteria_trees(roots: QuerySet, trigger_for: Callable[[int, int], str]) -> None:
    """
    Archive the whole criteria tree of each competency whose root group is in ``roots``, in ``tag_id`` order.

    Runs after the archive that triggered it has committed. Each competency is handled in its own transaction, under
    its ``Tag`` row lock, so only one competency is locked at a time. Every live group and criterion is
    archived and none is deleted, including a group with no learner progress, so an administrator's tag removal
    never loses an authored rule. The ObjectTags that only the archived criteria use are archived too, as ADR 0003
    Decision 3 requires. They are locked against deletion first, so the delete that follows archives them. A group
    or criterion that is already archived is not written again.

    Archiving those ObjectTags sends ``object_tags_archived``, whose own cleanup runs once the competency's
    transaction commits. It finds no live criterion on them and changes nothing.

    ``trigger_for`` maps a ``(tag_id, taxonomy_id)`` pair to the trigger text that goes in the failure log.
    """
    for tag_id, taxonomy_id in roots.order_by("tag_id").values_list("tag_id", "tag__taxonomy_id"):
        _archive_criteria_tree(tag_id, trigger_for(tag_id, taxonomy_id))


@receiver(tags_archived, sender=Tag)
def _archive_criteria_trees_of_archived_tags(tag_ids: list[int], **kwargs) -> None:
    """
    Archive the whole criteria tree of each competency whose tag was just archived.

    The tagging app sends ``tags_archived`` inside the transaction that archived the rows, and the cleanup runs once
    that transaction commits. Ids of tags that are not archived by then are ignored. A competency's tree is the root
    group of its tag and every group and criterion beneath it.
    """
    roots = CompetencyCriteriaGroup.objects.filter(parent__isnull=True, tag_id__in=tag_ids, tag__archived=True)
    transaction.on_commit(
        lambda: _archive_criteria_trees(roots, lambda tag_id, _taxonomy_id: f"Tag {tag_id} archived"), robust=True
    )


@receiver(taxonomies_archived, sender=Taxonomy)
def _archive_criteria_trees_of_archived_taxonomies(taxonomy_ids: list[int], **kwargs) -> None:
    """
    Archive the whole criteria tree of each competency whose taxonomy was just archived.

    The tagging app sends ``taxonomies_archived`` inside the transaction that archived the rows, and the cleanup runs
    once that transaction commits. Ids of taxonomies that are not archived by then are ignored.
    """
    roots = CompetencyCriteriaGroup.objects.filter(
        parent__isnull=True, tag__taxonomy_id__in=taxonomy_ids, tag__taxonomy__archived=True
    )
    transaction.on_commit(
        lambda: _archive_criteria_trees(roots, lambda _tag_id, taxonomy_id: f"Taxonomy {taxonomy_id} archived"),
        robust=True,
    )


@receiver(post_delete, sender=CompetencyCriterion)
def _clean_up_groups_after_criterion_deleted_with_object_tag(
    instance: CompetencyCriterion, origin=None, **kwargs
) -> None:
    """
    Clean up the groups above a criterion that was deleted together with its ``ObjectTag``.

    Fires only for an unlocked ``ObjectTag``: deleting a locked one archives it instead, so its criteria are
    never deleted. The cleanup runs after the delete commits.
    """
    if not _is_delete_of(origin, ObjectTag):
        return
    transaction.on_commit(partial(
        _delete_or_archive_emptied_groups_upward_from,
        instance.group_id,
        f"CompetencyCriterion {instance.pk} deleted with ObjectTag {instance.object_tag_id}",
    ))


@receiver(object_tags_archived, sender=ObjectTag)
def _archive_criteria_and_emptied_groups_of_archived_object_tags(object_tag_ids: list[int], **kwargs) -> None:
    """
    Archive the live criteria that use newly archived ``ObjectTag`` rows, and each group left with no live children.

    The tagging app sends this signal, inside the transaction that archived the ObjectTags, when it removes a
    deletion-locked ``ObjectTag``. The criteria on it survive the removal, so they are archived here. Tagging the
    content again revives the ObjectTag and leaves the criteria archived.

    The cleanup runs once that transaction commits. Each competency is cleaned up in its own transaction, and its live
    criteria are read under its ``Tag`` row lock.
    """
    transaction.on_commit(lambda: _archive_criteria_of_archived_object_tags(object_tag_ids), robust=True)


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

    Two cleanups run after the delete commits, each in a transaction of its own. The root cleanup deletes or
    archives the root group if nothing live is left under it. The object tag cleanup takes the ``ObjectTag`` ids
    the ``pre_delete`` receiver remembered on the instance and archives or deletes each one that no active
    criterion uses.

    The two cleanups are independent and best-effort. The object tags are cleaned up even when the root
    cleanup fails or finds nothing to do.
    """
    if not _is_delete_of(origin, CourseRun) or instance.course_id is None:
        return
    # Django sets instance.pk to None once the delete finishes, so every argument is read here and not at commit.
    trigger = f"CompetencyCriteriaGroup {instance.pk} deleted with CourseRun {instance.course_id}"
    if instance.parent_id is not None:
        transaction.on_commit(partial(_delete_or_archive_emptied_groups_upward_from, instance.parent_id, trigger))
    remembered_ids: set[int] = getattr(instance, "_cleanup_object_tag_ids", set())
    transaction.on_commit(partial(_archive_or_delete_object_tags_left_unused, remembered_ids, instance.tag_id, trigger))
