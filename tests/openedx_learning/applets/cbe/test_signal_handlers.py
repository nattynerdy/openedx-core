"""
Tests for the receivers that keep criteria groups in step with the deletion of their criteria, and with the
archiving of their ObjectTags, tags, and taxonomies.
"""
import json
import logging
import re
from collections.abc import Callable
from decimal import Decimal
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import DatabaseError, OperationalError, connection, transaction
from django.db.models import ProtectedError
from django.test.utils import CaptureQueriesContext
from simple_history.models import HistoricalRecords

from openedx_catalog.models import CourseRun
from openedx_learning.api import (
    GradedObjectScore,
    delete_or_archive_competency_criteria_group,
    delete_or_archive_competency_criterion,
    record_graded_object_statuses,
    roll_up_competency_statuses,
)
from openedx_learning.applets.cbe import api as cbe_api
from openedx_learning.applets.cbe import signal_handlers
from openedx_learning.applets.cbe.api import _archive_competency_criteria_subtree, _bulk_archive_with_history
from openedx_learning.applets.cbe.rule_payloads import RuleType
from openedx_learning.applets.cbe.signal_handlers import _archive_criteria_tree, _try_to_archive_criteria_trees_together
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    CompetencyTaxonomy,
    LogicOperator,
    MasteryStatus,
    StudentCompetencyCriterionStatus,
    StudentCompetencyStatus,
)
from openedx_tagging.api import delete_object_tags, delete_taxonomy, lock_object_tags_for_deletion, tag_object
from openedx_tagging.import_export import ParserFormat
from openedx_tagging.import_export.api import import_tags
from openedx_tagging.models import ObjectTag, Tag, Taxonomy
from openedx_tagging.signals import object_tags_archived, tags_archived, taxonomies_archived
from tests.openedx_tagging.utils import OBJECT_IDS_TASK_PATCH_TARGET, queued_object_id_chunks

from .utils import make_criterion, make_object_tag

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("allow_object_level_tagging")]

# The conftest `object_tag` fixture tags Fall2026 block p1, which is where the tests below start their deletes.
OTHER_OBJECT_ID = "block-v1:Org1+Python100+Fall2026+problem+p2"
THIRD_OBJECT_ID = "block-v1:Org1+Python100+Fall2026+problem+p3"
FOURTH_OBJECT_ID = "block-v1:Org1+Python100+Fall2026+problem+p4"
SPRING_OBJECT_ID = "block-v1:Org1+Python100+Spring2027+problem+p1"


def _create_root_course_level_and_leaf_groups(
    tag: Tag, course_run: CourseRun
) -> tuple[CompetencyCriteriaGroup, CompetencyCriteriaGroup, CompetencyCriteriaGroup]:
    """Return (root, course_level, leaf) for `tag` scoped to `course_run`."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=course_run)
    leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    return root, course_level, leaf


def _second_run(course_run: CourseRun) -> CourseRun:
    """Create the Spring2027 run of the same catalog course."""
    return CourseRun.objects.create(catalog_course=course_run.catalog_course, run_code="Spring2027")


def _archived(group: CompetencyCriteriaGroup) -> bool:
    """Return the group's archived flag as stored."""
    return CompetencyCriteriaGroup.objects.get(pk=group.pk).archived


def _criterion_archived(criterion: CompetencyCriterion) -> bool:
    """Return the criterion's archived flag as stored."""
    return CompetencyCriterion.objects.get(pk=criterion.pk).archived


def _history_count(model_name: str, ids: list[int]) -> int:
    """
    Return how many history rows the given ``CompetencyCriterion`` or ``CompetencyCriteriaGroup`` ids have.

    The historical model comes from the app registry because simple_history's ``.history`` has no type stubs.
    """
    return apps.get_model("openedx_learning", f"Historical{model_name}").objects.filter(id__in=ids).count()


def _newest_criterion_history_row(criterion: CompetencyCriterion):
    """Return the newest historical row of `criterion`."""
    historical = apps.get_model("openedx_learning", "HistoricalCompetencyCriterion")
    return historical.objects.filter(id=criterion.pk).order_by("-history_date", "-history_id").first()


def _archive_locked_object_tag(object_tag: ObjectTag, taxonomy: CompetencyTaxonomy) -> None:
    """Lock ``object_tag`` and remove it with tag_object(), which archives it instead of deleting it."""
    lock_object_tags_for_deletion([object_tag.pk])
    tag_object(object_tag.object_id, taxonomy, [])


def _record_learner_status(user, now, criterion: CompetencyCriterion) -> StudentCompetencyCriterionStatus:
    """Create a learner's DEMONSTRATED status on ``criterion``."""
    return StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )


def _assert_learner_status_unchanged(status: StudentCompetencyCriterionStatus) -> None:
    """Assert the learner status row still exists with the status and modified time it was created with."""
    stored = StudentCompetencyCriterionStatus.objects.get(pk=status.pk)
    assert stored.status_id == status.status_id
    assert stored.modified == status.modified


def _newest_history_row(group: CompetencyCriteriaGroup):
    """Return the newest historical row of `group`, which may no longer exist."""
    historical = apps.get_model("openedx_learning", "HistoricalCompetencyCriteriaGroup")
    return historical.objects.filter(id=group.pk).order_by("-history_date", "-history_id").first()


def test_tag_object_removal_removes_the_whole_empty_lineage(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """An ObjectTag removed through tag_object() takes its criterion and every group it leaves empty."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    # tag_object() deletes through a queryset, so the origin is a QuerySet[ObjectTag].
    tag_object(object_tag.object_id, competency_taxonomy, [])

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).exists()


def test_a_sibling_leaf_with_a_criterion_keeps_the_course_level_group_and_the_root(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """A sibling leaf that still holds a criterion keeps the course-level group and the root in place."""
    # root > Fall course level > [leaf_a (rule on block p1), leaf_b (rule on block p2)]
    root, course_level, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    leaf_b = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    object_tag_of_leaf_b = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    make_criterion(group=leaf_b, object_tag=object_tag_of_leaf_b, rule_profile=default_rule_profile)

    delete_object_tags(object_tag.object_id)

    assert not CompetencyCriteriaGroup.objects.filter(pk=leaf_a.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf_b.pk]).count() == 3


def test_queryset_origin_removes_both_leaves_the_course_level_group_and_the_root(
    *, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """One ObjectTag with criteria in two leaves empties both leaves, the course-level group and the root."""
    # root > Fall course level > [leaf_1 (rule on block p1), leaf_2 (rule on block p1)]
    root, course_level, leaf_1 = _create_root_course_level_and_leaf_groups(tag, course_run)
    leaf_2 = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    make_criterion(group=leaf_1, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=leaf_2, object_tag=object_tag, rule_profile=default_rule_profile)

    delete_object_tags(object_tag.object_id)  # a QuerySet[ObjectTag] origin

    group_ids = [root.pk, course_level.pk, leaf_1.pk, leaf_2.pk]
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=group_ids).exists()


def test_two_rules_in_one_leaf_deleted_together_remove_the_lineage_without_a_warning(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile, caplog,
) -> None:
    """The second criterion's receiver finds the lineage already gone and has nothing to do."""
    # root > Fall course level > leaf (rule on block p1, rule on block p2)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    object_tag_on_block_p2 = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=leaf, object_tag=object_tag_on_block_p2, rule_profile=default_rule_profile)

    ObjectTag.objects.filter(pk__in=[object_tag.pk, object_tag_on_block_p2.pk]).delete()

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).exists()
    assert not caplog.records


def test_two_competencies_on_one_subsection_clean_up_independently(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """Deleting a subsection's tags removes the lineage that is now empty and keeps the one still in use."""
    # competency A: root_a > Fall course level > leaf_a (rule on block p1)
    # competency B: root_b > Fall course level > leaf_b (rule on block p1, rule on block p2)
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Revising Poetry")
    root_a, course_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    root_b, course_b, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    object_tag_b_on_block_p1 = make_object_tag(competency_taxonomy, tag_b, object_tag.object_id)
    object_tag_on_block_p2 = make_object_tag(competency_taxonomy, tag_b, OTHER_OBJECT_ID)
    make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=leaf_b, object_tag=object_tag_b_on_block_p1, rule_profile=default_rule_profile)
    make_criterion(group=leaf_b, object_tag=object_tag_on_block_p2, rule_profile=default_rule_profile)

    delete_object_tags(object_tag.object_id)

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root_a.pk, course_a.pk, leaf_a.pk]).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root_b.pk, course_b.pk, leaf_b.pk]).count() == 3


def _delete_the_locked_object_tag_with_delete_object_tags(object_tag: ObjectTag, _taxonomy: CompetencyTaxonomy) -> None:
    """Lock ``object_tag`` and delete it with delete_object_tags(), which archives it instead."""
    lock_object_tags_for_deletion([object_tag.pk])
    delete_object_tags(object_tag.object_id)


@pytest.mark.parametrize(
    "archive_the_locked_object_tag",
    [
        pytest.param(_delete_the_locked_object_tag_with_delete_object_tags, id="delete_object_tags"),
        pytest.param(_archive_locked_object_tag, id="tag_object"),
    ],
)
def test_archiving_a_locked_object_tag_archives_it_and_its_criterion_and_groups(
    archive_the_locked_object_tag: Callable,
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """A locked ObjectTag is archived by its removal, which archives its criterion and groups instead of deleting."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    archive_the_locked_object_tag(object_tag, competency_taxonomy)

    assert ObjectTag.objects.get(pk=object_tag.pk).archived is True
    assert _criterion_archived(criterion) is True
    assert _archived(leaf) is True
    assert _archived(course_level) is True
    assert _archived(root) is True


def _delete_criterion_through_the_api(criterion, user):
    """Delete the criterion the way the authoring API does, which walks the groups itself."""
    delete_or_archive_competency_criterion(criterion.id, user)


def _delete_group_through_the_api(criterion, user):
    """Delete the criterion's leaf group the way the authoring API does, which walks the groups itself."""
    delete_or_archive_competency_criteria_group(criterion.group_id, user)


def _delete_tag(criterion, _user):
    """Delete the competency Tag, which cascades to its groups and criteria."""
    criterion.group.tag.delete()


def _delete_taxonomy(criterion, _user):
    """Delete the taxonomy, which cascades to its tags and criteria groups and nulls the object tags' taxonomy."""
    criterion.object_tag.taxonomy.delete()


@pytest.mark.parametrize(
    "make_delete",
    [
        _delete_criterion_through_the_api,
        _delete_group_through_the_api,
        _delete_tag,
        _delete_taxonomy,
    ],
)
def test_other_origins_never_run_the_group_walk(
    make_delete: Callable,
    *, user, tag, course_run, object_tag, default_rule_profile, monkeypatch,
) -> None:
    """A criterion that goes away for any reason but its ObjectTag's deletion never makes the receiver walk."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    group_walk_calls: list[tuple] = []

    def _record_group_walk_call(*args, **_kwargs):
        group_walk_calls.append(args)

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _record_group_walk_call)

    make_delete(criterion, user)

    assert not group_walk_calls
    assert not CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk]).exists()


def test_a_leaf_that_also_holds_an_archived_criterion_is_archived_not_removed(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """A leaf still holding an archived criterion is archived; a live sibling leaf keeps the ancestors unchanged."""
    # root > Fall course level > [leaf (rule on block p1, archived rule on block p2), other_leaf (rule on block p3)]
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    other_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    object_tag_of_archived_criterion = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    CompetencyCriterion.objects.create(
        group=leaf, object_tag=object_tag_of_archived_criterion, rule_profile=default_rule_profile, archived=True,
    )
    object_tag_of_live_criterion = make_object_tag(competency_taxonomy, tag, THIRD_OBJECT_ID)
    make_criterion(group=other_leaf, object_tag=object_tag_of_live_criterion, rule_profile=default_rule_profile)

    delete_object_tags(object_tag.object_id)

    assert _archived(leaf) is True
    assert _archived(course_level) is False
    assert _archived(root) is False
    assert _archived(other_leaf) is False


def test_a_course_level_group_left_with_only_archived_leaves_is_archived_too(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """A course-level group whose remaining leaves are all archived is archived; another course keeps the root."""
    # root > [Fall course level > [leaf_losing_its_only_rule (rule on block p1),
    #                             archived_leaf (archived rule on block p2)],
    #         Spring course level > spring_leaf (rule on Spring block p1)]
    root, course_level, leaf_losing_its_only_rule = _create_root_course_level_and_leaf_groups(tag, course_run)
    archived_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level, archived=True)
    make_criterion(group=leaf_losing_its_only_rule, object_tag=object_tag, rule_profile=default_rule_profile)
    CompetencyCriterion.objects.create(
        group=archived_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )
    spring_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=_second_run(course_run))
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level)
    make_criterion(
        group=spring_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
    )

    delete_object_tags(object_tag.object_id)

    assert not CompetencyCriteriaGroup.objects.filter(pk=leaf_losing_its_only_rule.pk).exists()
    assert _archived(course_level) is True
    assert _archived(root) is False
    assert _archived(spring_level) is False
    assert _archived(spring_leaf) is False


def test_archiving_the_last_live_leaf_archives_every_ancestor_up_to_the_root(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """With only an archived rule left in the leaf, the leaf, the course-level group and the root are archived."""
    # root > Fall course level > leaf (rule on block p1, archived rule on block p2)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    CompetencyCriterion.objects.create(
        group=leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )

    delete_object_tags(object_tag.object_id)

    assert _archived(leaf) is True
    assert _archived(course_level) is True
    assert _archived(root) is True


def test_the_cleanup_leaves_a_history_row_for_each_group_it_removes_or_archives(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """The history tables show the group the cleanup deleted and the group it archived."""
    # root > Fall course level > [leaf_losing_its_only_rule (rule on block p1),
    #                            archived_leaf (archived rule on block p2)]
    _, course_level, leaf_losing_its_only_rule = _create_root_course_level_and_leaf_groups(tag, course_run)
    archived_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level, archived=True)
    make_criterion(group=leaf_losing_its_only_rule, object_tag=object_tag, rule_profile=default_rule_profile)
    CompetencyCriterion.objects.create(
        group=archived_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )

    delete_object_tags(object_tag.object_id)

    assert _newest_history_row(leaf_losing_its_only_rule).history_type == "-"
    newest_row_of_course_level = _newest_history_row(course_level)
    assert newest_row_of_course_level.history_type == "~"
    assert newest_row_of_course_level.archived is True


def test_the_history_of_removed_groups_names_the_user_of_the_request_that_deleted_the_object_tag(
    *, user, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """With a request in django-simple-history's context, as its middleware sets it, the groups' rows name its user."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    HistoricalRecords.context.request = SimpleNamespace(user=user)
    try:
        delete_object_tags(object_tag.object_id)
    finally:
        del HistoricalRecords.context.request

    for group in (leaf, course_level, root):
        newest_row = _newest_history_row(group)
        assert newest_row.history_type == "-"
        assert newest_row.history_user == user


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("migration_seed_rows")
def test_a_learner_demonstrates_the_competency_by_the_remaining_rule_once_the_other_rule_is_removed(
    *, user, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """The emptied leaf no longer blocks the course-level AND group, so full marks on the other rule suffice."""
    # root > Fall course level (AND) > [leaf_s (rule on block p1), leaf_t (rule on block p2)]
    _, course_level, leaf_s = _create_root_course_level_and_leaf_groups(tag, course_run)
    course_level.logic_operator = LogicOperator.AND
    course_level.save(update_fields=["logic_operator"])
    leaf_t = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    object_tag_s = object_tag
    object_tag_t = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    make_criterion(group=leaf_s, object_tag=object_tag_s, rule_profile=default_rule_profile)
    make_criterion(group=leaf_t, object_tag=object_tag_t, rule_profile=default_rule_profile)

    delete_object_tags(object_tag_s.object_id)
    with transaction.atomic():
        record_graded_object_statuses(
            user_id=user.id, scores=[GradedObjectScore(object_id=object_tag_t.object_id, fraction=Decimal("1"))],
        )
    roll_up_competency_statuses(user_id=user.id, object_ids=[object_tag_t.object_id])

    assert not CompetencyCriteriaGroup.objects.filter(pk=leaf_s.pk).exists()
    competency_status = StudentCompetencyStatus.objects.get(user=user, tag=tag)
    assert competency_status.status_id == MasteryStatus.DEMONSTRATED


def test_a_group_cleanup_failure_leaves_the_groups_warns_and_lets_the_delete_finish(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
) -> None:
    """A failure inside the walk keeps every group, logs one warning with the traceback, and the delete completes."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _fail_group_cleanup(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _fail_group_cleanup)

    delete_object_tags(object_tag.object_id)

    assert not CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).count() == 3
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"Group cleanup failed after CompetencyCriterion {criterion.pk} deleted with ObjectTag {object_tag.pk}; "
        f"CompetencyCriteriaGroup left in place: {leaf.pk}"
    )
    assert record.exc_info is not None


def test_a_lock_error_is_not_swallowed(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch,
) -> None:
    """A database OperationalError, such as a MySQL deadlock, propagates out of the delete."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _deadlock(*_args, **_kwargs):
        raise OperationalError("Deadlock found")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _deadlock)

    with pytest.raises(OperationalError):
        delete_object_tags(object_tag.object_id)


def test_a_failure_after_removing_the_leaf_rolls_the_removal_back(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
) -> None:
    """A failure after the leaf was deleted undoes that deletion, so the leaf stays in place, empty."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _remove_the_leaf_then_fail(group, _user):
        CompetencyCriteriaGroup.objects.filter(pk=group.pk).delete()
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _remove_the_leaf_then_fail)

    delete_object_tags(object_tag.object_id)

    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).count() == 3
    assert not CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING


@pytest.mark.parametrize(
    "delete",
    [
        lambda run: run.delete(),
        lambda run: CourseRun.objects.filter(pk=run.pk).delete(),
    ],
    ids=["instance", "queryset"],
)
def test_deleting_the_only_course_under_a_root_removes_the_root_and_its_object_tags(
    delete: Callable, *, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """The root left with no course below it is removed, and so is the ObjectTag no criterion uses any more."""
    # root > Fall course level > leaf (rule on block p1)
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    delete(course_run)

    assert not CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()


def test_the_root_survives_when_another_course_still_has_groups(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """A second course's groups under the same root keep the root in place and unarchived."""
    # root > [Fall course level > leaf (rule on block p1), Spring course level > spring_leaf (rule on Spring block p1)]
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    spring_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=_second_run(course_run))
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level)
    make_criterion(
        group=spring_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
    )

    course_run.delete()

    assert CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert _archived(root) is False


def test_the_root_is_archived_when_only_another_courses_archived_groups_remain(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """Deleting this course archives the root, and removes the ObjectTag no criterion uses any more."""
    # root > [Fall course level > leaf (rule on block p1),
    #         Spring course level (archived) > spring_leaf (archived) > archived rule on Spring block p1]
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    spring_level = CompetencyCriteriaGroup.objects.create(
        tag=tag, parent=root, course=_second_run(course_run), archived=True,
    )
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level, archived=True)
    CompetencyCriterion.objects.create(
        group=spring_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )

    course_run.delete()

    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, spring_level.pk, spring_leaf.pk]).count() == 3
    assert _archived(root) is True


def test_an_already_locked_object_tag_nothing_uses_is_archived_by_a_course_deletion(
    *, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """A locked ObjectTag that no criterion uses after the course is gone is archived, not deleted."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])

    course_run.delete()

    object_tag_after_delete = ObjectTag.objects.get(pk=object_tag.pk)
    assert object_tag_after_delete.archived is True
    assert object_tag_after_delete.deletion_locked is True


def test_one_delete_archives_a_locked_object_tag_and_removes_an_unlocked_one_with_its_groups(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """A single delete archives the locked ObjectTag and its rule, and cleans up after the unlocked one."""
    # competency A: root_a > Fall course level > leaf_a (rule on block p1, on the locked ObjectTag)
    # competency B: root_b > Fall course level > leaf_b (rule on block p1, on the unlocked ObjectTag)
    shared_object_id = object_tag.object_id
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Revising Poetry")
    _, _, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    root_b, course_b, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    object_tag_b = make_object_tag(competency_taxonomy, tag_b, shared_object_id)
    criterion_a = make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    criterion_b = make_criterion(group=leaf_b, object_tag=object_tag_b, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])

    delete_object_tags(shared_object_id)

    assert ObjectTag.objects.get(pk=object_tag.pk).archived is True
    assert _criterion_archived(criterion_a) is True
    assert _archived(leaf_a) is True
    assert not ObjectTag.objects.filter(pk=object_tag_b.pk).exists()
    assert not CompetencyCriterion.objects.filter(pk=criterion_b.pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root_b.pk, course_b.pk, leaf_b.pk]).exists()


def test_a_course_with_learner_status_cannot_be_deleted(
    *, user, now, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """Learner status on a criterion blocks the course deletion, and nothing is cleaned up."""
    # root > Fall course level > leaf (rule on block p1, with a learner status)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    with pytest.raises(ProtectedError):
        course_run.delete()

    assert CourseRun.objects.filter(pk=course_run.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).count() == 3
    assert CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    assert ObjectTag.objects.filter(pk=object_tag.pk).exists()


def test_two_runs_sharing_a_root_deleted_in_one_queryset_remove_the_root_once(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """The second course-level group finds the root already gone, and still cleans up its object tags."""
    # root > [Fall course level > leaf (rule on block p1), Spring course level > spring_leaf (rule on Spring block p1)]
    spring_run = _second_run(course_run)
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    spring_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=spring_run)
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level)
    spring_object_tag = make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=spring_leaf, object_tag=spring_object_tag, rule_profile=default_rule_profile)

    CourseRun.objects.filter(pk__in=[course_run.pk, spring_run.pk]).delete()

    assert not CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert not ObjectTag.objects.filter(pk__in=[object_tag.pk, spring_object_tag.pk]).exists()


def _delete_the_object_tags_then_the_course_run(course_run: CourseRun, object_id: str) -> None:
    """Delete the object's ObjectTags, then the course run."""
    delete_object_tags(object_id)
    course_run.delete()


def _delete_the_course_run_then_the_object_tags(course_run: CourseRun, object_id: str) -> None:
    """Delete the course run, then the object's ObjectTags, of which none is left."""
    course_run.delete()
    delete_object_tags(object_id)


@pytest.mark.parametrize(
    "delete_both",
    [_delete_the_object_tags_then_the_course_run, _delete_the_course_run_then_the_object_tags],
    ids=["object_tag_first", "course_run_first"],
)
def test_deleting_the_object_tag_and_the_course_run_in_either_order_leaves_no_group_and_no_object_tag(
    delete_both: Callable, *, tag, course_run, object_tag, default_rule_profile, caplog,
) -> None:
    """Whichever delete comes first, the second finds nothing left to clean up, and nothing warns."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    delete_both(course_run, object_tag.object_id)

    assert not CompetencyCriteriaGroup.objects.filter(tag=tag).exists()
    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()
    assert not caplog.records


def test_a_failed_object_tag_cleanup_warns_keeps_the_object_tags_and_lets_the_delete_finish(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
) -> None:
    """The object tag cleanup failing never undoes the course deletion or the root removal."""
    # root > Fall course level > leaf (rule on block p1)
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    course_run_pk = course_run.pk

    def _fail_object_tag_cleanup(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_archive_or_delete_unused_object_tags", _fail_object_tag_cleanup)

    course_run.delete()

    assert not CourseRun.objects.filter(pk=course_run_pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert ObjectTag.objects.filter(pk=object_tag.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage().endswith(f"; ObjectTags left in place: [{object_tag.pk}]")
    assert record.exc_info is not None


def test_a_failure_after_deleting_the_object_tags_rolls_that_deletion_back(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
) -> None:
    """A failure after the ObjectTag was deleted undoes that deletion, while the course is still deleted."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    course_run_pk = course_run.pk

    def _delete_the_object_tags_then_fail(object_tag_ids):
        ObjectTag.objects.filter(pk__in=object_tag_ids).delete()
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_archive_or_delete_unused_object_tags", _delete_the_object_tags_then_fail)

    course_run.delete()

    assert not CourseRun.objects.filter(pk=course_run_pk).exists()
    assert ObjectTag.objects.filter(pk=object_tag.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING


def test_a_failed_group_cleanup_on_a_course_run_delete_warns_and_lets_the_delete_finish(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
) -> None:
    """
    A failing walk keeps the root, and the object tag cleanup still runs.

    The course-level group and the leaf are gone because the course delete's own cascade removes them.
    """
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    course_run_pk = course_run.pk

    def _fail_group_cleanup(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _fail_group_cleanup)

    course_run.delete()

    assert not CourseRun.objects.filter(pk=course_run_pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[course_level.pk, leaf.pk]).exists()
    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"Group cleanup failed after CompetencyCriteriaGroup {course_level.pk} deleted with CourseRun "
        f"{course_run_pk}; CompetencyCriteriaGroup left in place: {root.pk}"
    )
    assert record.exc_info is not None


def test_a_lock_error_in_the_object_tag_cleanup_is_not_swallowed(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch,
) -> None:
    """A database OperationalError raised by the object tag cleanup propagates out of the course delete."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _deadlock(*_args, **_kwargs):
        raise OperationalError("Deadlock found")

    monkeypatch.setattr(signal_handlers, "_archive_or_delete_unused_object_tags", _deadlock)

    with pytest.raises(OperationalError):
        course_run.delete()


def test_two_criteria_in_one_group_archive_the_group_once(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """Both criteria are archived, and the group they share is written once, not once per criterion."""
    # root > Fall course level > leaf (rule on block p1, rule on block p2)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    other_object_tag = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    first = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    second = make_criterion(group=leaf, object_tag=other_object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk, other_object_tag.pk])
    leaf_history = _history_count("CompetencyCriteriaGroup", [leaf.pk])

    ObjectTag.objects.filter(pk__in=[object_tag.pk, other_object_tag.pk]).delete()

    assert CompetencyCriterion.objects.filter(pk__in=[first.pk, second.pk], archived=True).count() == 2
    assert _archived(leaf) is True
    assert _history_count("CompetencyCriteriaGroup", [leaf.pk]) == leaf_history + 1


def _archive_through_the_object_tag(object_tag: ObjectTag, taxonomy: CompetencyTaxonomy, _tag: Tag) -> None:
    """Archive the criterion by removing its locked ObjectTag."""
    _archive_locked_object_tag(object_tag, taxonomy)


def _archive_through_the_tag(object_tag: ObjectTag, taxonomy: CompetencyTaxonomy, tag: Tag) -> None:
    """Archive the criterion by archiving its competency tag, after locking the ObjectTag."""
    lock_object_tags_for_deletion([object_tag.pk])
    _archive_tags_through_the_taxonomy(taxonomy, tag)


@pytest.mark.parametrize(
    "archive",
    [
        pytest.param(_archive_through_the_object_tag, id="object_tag_archive"),
        pytest.param(_archive_through_the_tag, id="tag_archive"),
    ],
)
def test_the_archive_writes_history_rows_with_the_archived_flag_set(
    archive: Callable,
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """The history tables show the group and the criterion the archive wrote, with ``archived`` set."""
    # root > Fall course level > leaf (rule)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    archive(object_tag, competency_taxonomy, tag)

    newest_row_of_leaf = _newest_history_row(leaf)
    assert newest_row_of_leaf.history_type == "~"
    assert newest_row_of_leaf.archived is True
    newest_row_of_criterion = _newest_criterion_history_row(criterion)
    assert newest_row_of_criterion.history_type == "~"
    assert newest_row_of_criterion.archived is True


def test_reviving_an_object_tag_leaves_the_rule_archived(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """Tagging the content again revives the ObjectTag, while the criterion and its groups stay archived."""
    # root > Fall course level > leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    _archive_locked_object_tag(object_tag, competency_taxonomy)

    tag_object(object_tag.object_id, competency_taxonomy, [tag.value])

    assert ObjectTag.objects.get(pk=object_tag.pk).archived is False
    assert _criterion_archived(criterion) is True
    assert _archived(leaf) is True
    assert _archived(course_level) is True
    assert _archived(root) is True


@pytest.mark.parametrize("sibling_group", ["same_leaf", "sibling_leaf"])
def test_a_live_sibling_criterion_stops_the_archive_walk(
    sibling_group: str, *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """
    A live criterion next to the archived one keeps its own group and every group above it live.

    A sibling in the same leaf keeps that leaf live, and a sibling in another leaf keeps the course-level group
    and the root live.
    """
    # root > Fall course level > [leaf (rule), other_leaf (rule)], where other_leaf is leaf itself for "same_leaf"
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    other_leaf = leaf if sibling_group == "same_leaf" else CompetencyCriteriaGroup.objects.create(
        tag=tag, parent=course_level
    )
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    sibling = make_criterion(
        group=other_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
    )

    _archive_locked_object_tag(object_tag, competency_taxonomy)

    assert _criterion_archived(criterion) is True
    assert _criterion_archived(sibling) is False
    assert _archived(leaf) is (sibling_group == "sibling_leaf")
    assert _archived(other_leaf) is False
    assert _archived(course_level) is False
    assert _archived(root) is False


def test_archiving_the_object_tag_of_an_already_archived_rule_changes_nothing_more(
    *, user, now, tag, course_run, object_tag, default_rule_profile, django_assert_num_queries,
) -> None:
    """
    Archiving a criterion through the authoring API archives its ObjectTag, and that signal changes nothing more.

    The receiver is reached, finds no live criterion, and writes no further history row. Sent again, it runs one
    query, so it takes no group lock.
    """
    # root > Fall course level > leaf (rule with a learner status)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    group_ids = [leaf.pk, course_level.pk, root.pk]
    criterion_history = _history_count("CompetencyCriterion", [criterion.pk])
    group_history = _history_count("CompetencyCriteriaGroup", group_ids)
    sent: list[list[int]] = []

    def _record_sent_ids(object_tag_ids, **_kwargs):
        sent.append(object_tag_ids)

    object_tags_archived.connect(_record_sent_ids)
    try:
        delete_or_archive_competency_criterion(criterion.id, user)
    finally:
        object_tags_archived.disconnect(_record_sent_ids)

    assert sent == [[object_tag.pk]]
    assert ObjectTag.objects.get(pk=object_tag.pk).archived is True
    assert _criterion_archived(criterion) is True
    assert _archived(leaf) is True
    assert _archived(course_level) is True
    assert _archived(root) is True
    assert _history_count("CompetencyCriterion", [criterion.pk]) == criterion_history + 1
    assert _history_count("CompetencyCriteriaGroup", group_ids) == group_history + len(group_ids)
    with django_assert_num_queries(1):
        object_tags_archived.send(sender=ObjectTag, object_tag_ids=sent[0])


def test_the_object_tag_signal_from_a_group_archive_changes_nothing_more(
    *, user, now, tag, course_run, object_tag, default_rule_profile, django_assert_num_queries,
) -> None:
    """The signal sent from inside a group archive's own cleanup finds no live criteria and runs one query."""
    # root > Fall course level > leaf (rule with a learner status)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    sent: list[list[int]] = []

    def _record_sent_ids(object_tag_ids, **_kwargs):
        sent.append(object_tag_ids)

    object_tags_archived.connect(_record_sent_ids)
    try:
        delete_or_archive_competency_criteria_group(leaf.pk, user)
    finally:
        object_tags_archived.disconnect(_record_sent_ids)

    assert _criterion_archived(criterion) is True
    assert sent == [[object_tag.pk]]
    with django_assert_num_queries(1):
        object_tags_archived.send(sender=ObjectTag, object_tag_ids=sent[0])


def test_object_tags_archived_sent_twice_writes_nothing_the_second_time(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """Sending the same ids again, as a concurrent archive can, writes no history row."""
    # root > Fall course level > leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    _archive_locked_object_tag(object_tag, competency_taxonomy)
    group_ids = [leaf.pk, course_level.pk, root.pk]
    criterion_history = _history_count("CompetencyCriterion", [criterion.pk])
    group_history = _history_count("CompetencyCriteriaGroup", group_ids)

    object_tags_archived.send(sender=ObjectTag, object_tag_ids=[object_tag.pk])

    assert _history_count("CompetencyCriterion", [criterion.pk]) == criterion_history
    assert _history_count("CompetencyCriteriaGroup", group_ids) == group_history


def test_object_tags_archived_for_a_live_object_tag_changes_nothing(
    *, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """A signal that names an ObjectTag that is not archived leaves its live criterion and groups alone."""
    # root > Fall course level > leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    group_history = _history_count("CompetencyCriteriaGroup", [leaf.pk, course_level.pk, root.pk])

    object_tags_archived.send(sender=ObjectTag, object_tag_ids=[object_tag.pk])

    assert _criterion_archived(criterion) is False
    assert _archived(leaf) is False
    assert _archived(course_level) is False
    assert _archived(root) is False
    assert _history_count("CompetencyCriteriaGroup", [leaf.pk, course_level.pk, root.pk]) == group_history


def test_the_object_tag_archive_cleans_up_groups_in_tag_then_group_order(
    *, competency_taxonomy, tag, course_run, default_rule_profile,
) -> None:
    """
    Groups are cleaned up by competency tag, then by group, so every receiver takes the Tag locks in one order.

    The second competency's groups are created first, so they have the lower primary keys, while its tag has the
    higher one. Only the receiver's ordering makes the first competency's group the first one written, which shows in
    the history ids of the two leaf groups.
    """
    # competency B: root_b > Fall course level > leaf_b (rule on block p2)
    # competency A: root_a > Fall course level > leaf_a (rule on block p2)
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Other Competency")
    _, _, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    object_tag_b = make_object_tag(competency_taxonomy, tag_b, OTHER_OBJECT_ID)
    _, _, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    object_tag_a = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    make_criterion(group=leaf_b, object_tag=object_tag_b, rule_profile=default_rule_profile)
    make_criterion(group=leaf_a, object_tag=object_tag_a, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag_a.pk, object_tag_b.pk])

    delete_object_tags(OTHER_OBJECT_ID)

    assert _newest_history_row(leaf_a).history_id < _newest_history_row(leaf_b).history_id


def test_a_failed_object_tag_archive_cleanup_warns_and_leaves_the_criteria_unarchived(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile, monkeypatch, caplog,
) -> None:
    """A failure after the writes undoes that group's savepoint, criterion archive included; the archive stands."""
    # root > Fall course level > leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _archive_the_leaf_then_fail(group, _user):
        CompetencyCriteriaGroup.objects.filter(pk=group.pk).update(archived=True)
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _archive_the_leaf_then_fail)

    _archive_locked_object_tag(object_tag, competency_taxonomy)

    assert ObjectTag.objects.get(pk=object_tag.pk).archived is True
    assert _criterion_archived(criterion) is False
    assert _archived(leaf) is False
    assert _archived(course_level) is False
    assert _archived(root) is False
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"Group cleanup failed after ObjectTags [{object_tag.pk}] archived; "
        f"CompetencyCriteriaGroup left in place: {leaf.pk}"
    )
    assert record.exc_info is not None


def test_a_lock_error_in_the_object_tag_archive_cleanup_is_not_swallowed(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile, monkeypatch,
) -> None:
    """A database OperationalError propagates out of the archive that triggered the receiver, and undoes it."""
    # root > Fall course level > leaf (rule)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _deadlock(*_args, **_kwargs):
        raise OperationalError("Deadlock found")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _deadlock)

    with pytest.raises(OperationalError):
        _archive_locked_object_tag(object_tag, competency_taxonomy)

    assert ObjectTag.objects.get(pk=object_tag.pk).archived is False
    assert _criterion_archived(criterion) is False


def _archive_tags_through_the_taxonomy(taxonomy: CompetencyTaxonomy, *tags: Tag) -> None:
    """Archive ``tags``, each of which must have a deletion-locked ObjectTag."""
    taxonomy.delete_tags([competency_tag.value for competency_tag in tags])
    for competency_tag in tags:
        assert Tag.objects.get(pk=competency_tag.pk).archived is True


def test_archiving_a_tag_archives_its_competencys_whole_tree(
    *, user, now, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """
    Every live group and criterion of the competency, in both courses, is archived.

    Members that were already archived are not written again, and nothing else moves. Learner progress on the
    criterion is unchanged.
    """
    # root > [Fall course level > [leaf (rule), done_leaf (archived rule)],
    #         Spring course level > spring_leaf (rule)]
    # other competency: other_root > Fall course level > other_leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    learner_status = _record_learner_status(user, now, criterion)
    spring_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=_second_run(course_run))
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level)
    spring_criterion = make_criterion(
        group=spring_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
    )
    done_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level, archived=True)
    done_criterion = CompetencyCriterion.objects.create(
        group=done_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )
    other_tag = Tag.objects.create(taxonomy=competency_taxonomy, value="Other Competency")
    other_root, other_course_level, other_leaf = _create_root_course_level_and_leaf_groups(other_tag, course_run)
    other_criterion = make_criterion(
        group=other_leaf,
        object_tag=make_object_tag(competency_taxonomy, other_tag, THIRD_OBJECT_ID),
        rule_profile=default_rule_profile,
    )
    lock_object_tags_for_deletion([object_tag.pk])
    done_group_history = _history_count("CompetencyCriteriaGroup", [done_leaf.pk])
    done_criterion_history = _history_count("CompetencyCriterion", [done_criterion.pk])

    _archive_tags_through_the_taxonomy(competency_taxonomy, tag)

    assert Tag.objects.get(pk=tag.pk).archived is True
    assert _archived(root) is True
    assert _archived(course_level) is True
    assert _archived(leaf) is True
    assert _archived(spring_level) is True
    assert _archived(spring_leaf) is True
    assert _criterion_archived(criterion) is True
    assert _criterion_archived(spring_criterion) is True
    _assert_learner_status_unchanged(learner_status)
    assert _history_count("CompetencyCriteriaGroup", [done_leaf.pk]) == done_group_history
    assert _history_count("CompetencyCriterion", [done_criterion.pk]) == done_criterion_history
    assert _archived(other_root) is False
    assert _archived(other_course_level) is False
    assert _archived(other_leaf) is False
    assert _criterion_archived(other_criterion) is False


def test_archiving_a_tag_settles_the_competencys_object_tags(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """An ObjectTag only archived criteria use ends locked and archived, so a content delete cannot cascade."""
    # root > Fall course level > leaf (rule on block p1, rule on block p2)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion_on_locked_object_tag = make_criterion(
        group=leaf, object_tag=object_tag, rule_profile=default_rule_profile
    )
    unlocked_object_tag = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    criterion_on_unlocked_object_tag = make_criterion(
        group=leaf, object_tag=unlocked_object_tag, rule_profile=default_rule_profile
    )
    lock_object_tags_for_deletion([object_tag.pk])

    _archive_tags_through_the_taxonomy(competency_taxonomy, tag)

    unlocked_object_tag_after_tag_archive = ObjectTag.objects.get(pk=unlocked_object_tag.pk)
    assert unlocked_object_tag_after_tag_archive.deletion_locked is True
    assert unlocked_object_tag_after_tag_archive.archived is True
    delete_object_tags(OTHER_OBJECT_ID)
    assert _criterion_archived(criterion_on_locked_object_tag) is True
    assert _criterion_archived(criterion_on_unlocked_object_tag) is True


def test_archiving_a_tag_leaves_an_object_tag_revived_after_its_rule_was_archived(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """
    Archiving the tag later does not archive again an ObjectTag that tagging the content again revived.

    The rule was archived with its ObjectTag, and tagging the object again revived the ObjectTag. Only the rules
    the tag archive writes have their ObjectTags settled, so the revived one stays live.

    This state is reachable through the tagging API only. The frontend does not let an author tag content with a
    competency without creating a rule.
    """
    # root > Fall course level > leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    _archive_locked_object_tag(object_tag, competency_taxonomy)
    tag_object(object_tag.object_id, competency_taxonomy, [tag.value])
    assert ObjectTag.objects.get(pk=object_tag.pk).archived is False

    _archive_tags_through_the_taxonomy(competency_taxonomy, tag)

    stored = ObjectTag.objects.get(pk=object_tag.pk)
    assert stored.archived is False
    assert stored.deletion_locked is True
    assert Tag.objects.get(pk=tag.pk).archived is True
    assert _criterion_archived(criterion) is True
    assert _archived(leaf) is True
    assert _archived(course_level) is True
    assert _archived(root) is True


def test_import_replace_omitting_a_locked_competency_tag_archives_its_tree(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """A replace import that omits a competency tag with a locked ObjectTag archives the competency's tree."""
    # root > Fall course level > leaf (rule)
    tag.external_id = "COMP-A"
    tag.save()
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])
    file = BytesIO(json.dumps({"tags": [{"id": "COMP-B", "value": "Beta"}]}).encode())

    result, _task, _plan = import_tags(competency_taxonomy, file, ParserFormat.JSON, replace=True)

    assert result
    assert Tag.objects.get(pk=tag.pk).archived is True
    assert _archived(root) is True
    assert _archived(course_level) is True
    assert _archived(leaf) is True
    assert _criterion_archived(criterion) is True


def test_import_replace_omitting_an_unlocked_competency_tag_removes_its_tree(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """With no locked ObjectTag, a replace import that omits a competency tag leaves it no rules or groups."""
    # root > Fall course level > leaf (rule)
    tag.external_id = "COMP-A"
    tag.save()
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    file = BytesIO(json.dumps({"tags": [{"id": "COMP-B", "value": "Beta"}]}).encode())

    result, _task, _plan = import_tags(competency_taxonomy, file, ParserFormat.JSON, replace=True)

    assert result
    assert not Tag.objects.filter(pk=tag.pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).exists()
    assert not CompetencyCriterion.objects.filter(pk=criterion.pk).exists()


def test_import_replace_omitting_a_parent_and_its_children_archives_or_removes_each_competency_tree(
    *, user, now, competency_taxonomy, tag, course_run, default_rule_profile,
) -> None:
    """
    Child C has a locked ObjectTag and child D has none, and the import omits their parent P and both of them.

    P and C stay as archived tags, with their trees archived. D's tag is deleted with its tree. Learner progress on
    C's criterion is unchanged. P's rule is in the Spring course run, because a competency and its descendant
    cannot both have a live rule in one course.
    """
    # P: root_p > Spring course level > leaf_p (rule)
    # C: root_c > Fall course level > leaf_c (rule on a locked ObjectTag)
    # D: root_d > Fall course level > leaf_d (rule)
    tag.external_id = "COMP-P"
    tag.save()
    child_c = Tag.objects.create(taxonomy=competency_taxonomy, value="Child C", external_id="COMP-C", parent=tag)
    child_d = Tag.objects.create(taxonomy=competency_taxonomy, value="Child D", external_id="COMP-D", parent=tag)
    root_p, course_level_p, leaf_p = _create_root_course_level_and_leaf_groups(tag, _second_run(course_run))
    root_c, course_level_c, leaf_c = _create_root_course_level_and_leaf_groups(child_c, course_run)
    groups_d = _create_root_course_level_and_leaf_groups(child_d, course_run)
    criterion_p = make_criterion(
        group=leaf_p,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
    )
    object_tag_c = make_object_tag(competency_taxonomy, child_c, OTHER_OBJECT_ID)
    criterion_c = make_criterion(group=leaf_c, object_tag=object_tag_c, rule_profile=default_rule_profile)
    learner_status_c = _record_learner_status(user, now, criterion_c)
    criterion_d = make_criterion(
        group=groups_d[2],
        object_tag=make_object_tag(competency_taxonomy, child_d, THIRD_OBJECT_ID),
        rule_profile=default_rule_profile,
    )
    lock_object_tags_for_deletion([object_tag_c.pk])
    file = BytesIO(json.dumps({"tags": [{"id": "COMP-B", "value": "Beta"}]}).encode())

    result, _task, _plan = import_tags(competency_taxonomy, file, ParserFormat.JSON, replace=True)

    assert result
    assert Tag.objects.get(pk=tag.pk).archived is True
    assert Tag.objects.get(pk=child_c.pk).archived is True
    assert not Tag.objects.filter(pk=child_d.pk).exists()
    for group in (root_p, course_level_p, leaf_p, root_c, course_level_c, leaf_c):
        assert _archived(group) is True
    assert _criterion_archived(criterion_p) is True
    assert _criterion_archived(criterion_c) is True
    _assert_learner_status_unchanged(learner_status_c)
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[group.pk for group in groups_d]).exists()
    assert not CompetencyCriterion.objects.filter(pk=criterion_d.pk).exists()


def test_archiving_a_taxonomy_archives_every_competency_tree_in_it_in_tag_order(
    *, user, now, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """
    delete_taxonomy() archives every competency's tree in that taxonomy and leaves another taxonomy's trees live.

    Learner progress is unchanged. The trees are written in tag order.
    """
    # The second competency's tree is created first, so that its groups have the lower primary keys while its tag
    # has the higher one. Only the receiver's ordering by tag then makes the first competency's tree the first one
    # written, which shows in the history ids of the two roots.
    # competency B: root_b > Fall course level > leaf_b (rule)
    # competency A: root_a > Fall course level > leaf_a (rule)
    # other taxonomy: root_e > Fall course level > leaf_e (rule)
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Other Competency")
    root_b, course_level_b, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    root_a, course_level_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion_a = make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    learner_status_a = _record_learner_status(user, now, criterion_a)
    criterion_b = make_criterion(
        group=leaf_b,
        object_tag=make_object_tag(competency_taxonomy, tag_b, THIRD_OBJECT_ID),
        rule_profile=default_rule_profile,
    )
    elsewhere = CompetencyTaxonomy.objects.create(name="Teaching", export_id="teaching-v1")
    tag_elsewhere = Tag.objects.create(taxonomy=elsewhere, value="Lesson Planning")
    root_e, course_level_e, leaf_e = _create_root_course_level_and_leaf_groups(tag_elsewhere, course_run)
    criterion_e = make_criterion(
        group=leaf_e,
        object_tag=make_object_tag(elsewhere, tag_elsewhere, FOURTH_OBJECT_ID),
        rule_profile=default_rule_profile,
    )
    lock_object_tags_for_deletion([object_tag.pk])
    history_elsewhere = _history_count("CompetencyCriteriaGroup", [root_e.pk, course_level_e.pk, leaf_e.pk])

    delete_taxonomy(competency_taxonomy)

    assert CompetencyTaxonomy.objects.get(pk=competency_taxonomy.pk).archived is True
    assert _newest_history_row(root_a).history_id < _newest_history_row(root_b).history_id
    for group in (root_a, course_level_a, leaf_a, root_b, course_level_b, leaf_b):
        assert _archived(group) is True
    assert _criterion_archived(criterion_a) is True
    assert _criterion_archived(criterion_b) is True
    _assert_learner_status_unchanged(learner_status_a)
    assert _archived(root_e) is False
    assert _archived(course_level_e) is False
    assert _archived(leaf_e) is False
    assert _criterion_archived(criterion_e) is False
    assert _history_count("CompetencyCriteriaGroup", [root_e.pk, course_level_e.pk, leaf_e.pk]) == history_elsewhere


@pytest.mark.parametrize(
    ("signal", "sender", "ids_argument", "id_of"),
    [
        pytest.param(tags_archived, Tag, "tag_ids", lambda tag, _taxonomy: tag.pk, id="tag"),
        pytest.param(
            taxonomies_archived, Taxonomy, "taxonomy_ids", lambda _tag, taxonomy: taxonomy.pk, id="taxonomy"
        ),
    ],
)
def test_a_tag_or_taxonomy_signal_for_live_rows_changes_nothing(
    signal, sender, ids_argument, id_of,
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """A signal that names a tag or taxonomy that is not archived leaves the competency's live tree alone."""
    # root > Fall course level > leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    group_ids = [leaf.pk, course_level.pk, root.pk]
    group_history = _history_count("CompetencyCriteriaGroup", group_ids)

    signal.send(sender=sender, **{ids_argument: [id_of(tag, competency_taxonomy)]})

    assert _criterion_archived(criterion) is False
    assert _archived(leaf) is False
    assert _archived(course_level) is False
    assert _archived(root) is False
    assert _history_count("CompetencyCriteriaGroup", group_ids) == group_history


def test_a_tree_archive_for_a_root_that_is_gone_does_nothing(
    *, tag, course_run, object_tag, default_rule_profile, caplog,
) -> None:
    """A root group removed between the receiver's read and the lock leaves nothing to archive, and no warning."""
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    root_id = root.pk
    CompetencyCriteriaGroup.objects.filter(pk__in=[leaf.pk, course_level.pk, root.pk]).delete()
    criterion_history = _history_count("CompetencyCriterion", [criterion.pk])

    signal_handlers._archive_criteria_tree(root_id, tag.pk, "test")  # pylint: disable=protected-access

    assert not caplog.records
    assert _history_count("CompetencyCriterion", [criterion.pk]) == criterion_history


def test_a_failed_tree_archive_undoes_only_that_competency(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile, caplog, monkeypatch,
) -> None:
    """A failing tree archive undoes one competency; the other archives, the trigger commits, a warning names it."""
    # competency A: root_a > Fall course level > leaf_a (rule)
    # competency B: root_b > Fall course level > leaf_b (rule)
    root_a, course_level_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion_a = make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Other Competency")
    root_b, course_level_b, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    object_tag_b = make_object_tag(competency_taxonomy, tag_b, OTHER_OBJECT_ID)
    criterion_b = make_criterion(group=leaf_b, object_tag=object_tag_b, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk, object_tag_b.pk])

    def _archive_the_root_then_fail_for_the_first_competency(target_group, *args):
        if target_group.tag_id == tag.pk:
            # Write something first, so the test shows the savepoint undoing it.
            target_group.archived = True
            target_group.save(update_fields=["archived"])
            raise RuntimeError("boom")
        return _archive_competency_criteria_subtree(target_group, *args)

    monkeypatch.setattr(
        signal_handlers, "_archive_competency_criteria_subtree", _archive_the_root_then_fail_for_the_first_competency
    )

    _archive_tags_through_the_taxonomy(competency_taxonomy, tag, tag_b)

    assert Tag.objects.get(pk=tag.pk).archived is True
    assert Tag.objects.get(pk=tag_b.pk).archived is True
    assert _archived(root_a) is False
    assert _archived(course_level_a) is False
    assert _archived(leaf_a) is False
    assert _criterion_archived(criterion_a) is False
    assert _archived(root_b) is True
    assert _archived(course_level_b) is True
    assert _archived(leaf_b) is True
    assert _criterion_archived(criterion_b) is True
    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warning.getMessage() == (
        f"Group cleanup failed after Tag {tag.pk} archived; CompetencyCriteriaGroup left in place: {root_a.pk}"
    )
    assert warning.exc_info is not None


def test_a_lock_error_in_the_tree_archive_is_not_swallowed(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile, monkeypatch,
) -> None:
    """A database OperationalError propagates out of the archive that triggered the receiver, and undoes it."""
    # root > Fall course level > leaf (rule)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])

    def _deadlock(*_args, **_kwargs):
        raise OperationalError("Deadlock found")

    monkeypatch.setattr(signal_handlers, "_archive_competency_criteria_subtree", _deadlock)

    with pytest.raises(OperationalError):
        _archive_tags_through_the_taxonomy(competency_taxonomy, tag)

    assert Tag.objects.get(pk=tag.pk).archived is False
    assert _criterion_archived(criterion) is False
    assert _archived(root) is False
    assert _archived(course_level) is False
    assert _archived(leaf) is False


@pytest.mark.parametrize("archive_what", ["tag", "taxonomy"])
def test_archiving_a_tag_or_taxonomy_notifies_the_objects_of_locked_and_unlocked_object_tags(
    archive_what: str, django_capture_on_commit_callbacks,
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """
    Both objects are notified, the one with a locked ObjectTag and the one with an unlocked one.
    """
    # root > Fall course level > leaf (rule on block p1 with a locked ObjectTag, rule on block p2)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(
        group=leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
    )
    lock_object_tags_for_deletion([object_tag.pk])

    with patch(OBJECT_IDS_TASK_PATCH_TARGET) as mock_delay:
        with django_capture_on_commit_callbacks(execute=True):
            if archive_what == "tag":
                _archive_tags_through_the_taxonomy(competency_taxonomy, tag)
            else:
                delete_taxonomy(competency_taxonomy)

    notified_object_ids = {object_id for chunk in queued_object_id_chunks(mock_delay) for object_id in chunk}
    assert notified_object_ids == {object_tag.object_id, OTHER_OBJECT_ID}


def _make_competency_with_rules(
    taxonomy: CompetencyTaxonomy,
    course_run: CourseRun,
    rule_profile,
    value: str,
    *,
    parent: Tag | None = None,
    rule_count: int = 1,
) -> Tag:
    """Create a competency tag with root > course level > leaf and ``rule_count`` rules, each on a locked ObjectTag."""
    competency_tag = Tag.objects.create(taxonomy=taxonomy, value=value, parent=parent)
    _root, _course_level, leaf = _create_root_course_level_and_leaf_groups(competency_tag, course_run)
    object_tag_ids = []
    for index in range(rule_count):
        object_tag = make_object_tag(
            taxonomy, competency_tag, f"block-v1:Org1+Python100+Fall2026+problem+{value}-{index}"
        )
        make_criterion(group=leaf, object_tag=object_tag, rule_profile=rule_profile)
        object_tag_ids.append(object_tag.pk)
    lock_object_tags_for_deletion(object_tag_ids)
    return competency_tag


def _count_queries(action: Callable[[], None]) -> int:
    """Return how many queries ``action`` runs."""
    with CaptureQueriesContext(connection) as captured_queries:
        action()
    return len(captured_queries)


def _archive_the_taxonomy(taxonomy: CompetencyTaxonomy, _tag: Tag) -> None:
    """Archive the whole taxonomy."""
    delete_taxonomy(taxonomy)


def _archive_the_tag(taxonomy: CompetencyTaxonomy, tag: Tag) -> None:
    """Archive one tag of the taxonomy."""
    taxonomy.delete_tags([tag.value])


@pytest.mark.parametrize("archive", [_archive_the_tag, _archive_the_taxonomy], ids=["tag", "taxonomy"])
def test_the_tree_archive_query_count_does_not_grow_with_the_rules_in_the_tree(
    *, course_run, default_rule_profile, archive,
) -> None:
    """Archiving a competency with 1, 5 or 10 rules in its leaf group runs the same number of queries."""
    query_count_by_rule_count = {}
    for rule_count in (1, 5, 10):
        taxonomy = CompetencyTaxonomy.objects.create(name=f"Rules {rule_count}", export_id=f"rules-{rule_count}")
        competency_tag = _make_competency_with_rules(
            taxonomy, course_run, default_rule_profile, f"competency-{rule_count}", rule_count=rule_count
        )
        query_count_by_rule_count[rule_count] = _count_queries(partial(archive, taxonomy, competency_tag))

    assert query_count_by_rule_count[1] == query_count_by_rule_count[5] == query_count_by_rule_count[10]


def test_the_tree_archive_query_count_does_not_grow_with_the_groups_in_the_tree(
    *, course_run, default_rule_profile,
) -> None:
    """Two rules cost the same whether they share one leaf group or sit under two course runs' groups."""
    # one course: root > Fall course level > leaf (2 rules), 3 groups
    one_course_taxonomy = CompetencyTaxonomy.objects.create(name="One course", export_id="one-course")
    _make_competency_with_rules(one_course_taxonomy, course_run, default_rule_profile, "one-course", rule_count=2)
    # two courses: root > [Fall course level > leaf (rule), Spring course level > spring_leaf (rule)], 5 groups
    two_course_taxonomy = CompetencyTaxonomy.objects.create(name="Two courses", export_id="two-courses")
    two_course_tag = _make_competency_with_rules(two_course_taxonomy, course_run, default_rule_profile, "two-courses")
    root = CompetencyCriteriaGroup.objects.get(tag=two_course_tag, parent__isnull=True)
    spring_level = CompetencyCriteriaGroup.objects.create(
        tag=two_course_tag, parent=root, course=_second_run(course_run)
    )
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=two_course_tag, parent=spring_level)
    spring_object_tag = make_object_tag(two_course_taxonomy, two_course_tag, SPRING_OBJECT_ID)
    make_criterion(group=spring_leaf, object_tag=spring_object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([spring_object_tag.pk])

    query_count_with_three_groups = _count_queries(lambda: delete_taxonomy(one_course_taxonomy))
    query_count_with_five_groups = _count_queries(lambda: delete_taxonomy(two_course_taxonomy))

    assert CompetencyCriteriaGroup.objects.filter(tag=two_course_tag, archived=True).count() == 5
    assert query_count_with_three_groups == query_count_with_five_groups


def test_a_tree_archive_of_a_root_with_nothing_under_it_archives_the_root(
    *, competency_taxonomy, tag, object_tag,
) -> None:
    """A root group with no rules and no child groups is archived, with one history row for it."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    lock_object_tags_for_deletion([object_tag.pk])
    root_history = _history_count("CompetencyCriteriaGroup", [root.pk])

    _archive_tags_through_the_taxonomy(competency_taxonomy, tag)

    assert _archived(root) is True
    assert _history_count("CompetencyCriteriaGroup", [root.pk]) == root_history + 1


def test_a_tree_archive_inside_a_request_names_the_requests_user_in_every_history_row(
    *, user, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """With a request in django-simple-history's context, every row the tree archive writes names its user."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])
    HistoricalRecords.context.request = SimpleNamespace(user=user)
    try:
        _archive_tags_through_the_taxonomy(competency_taxonomy, tag)
    finally:
        del HistoricalRecords.context.request

    newest_rows = [_newest_history_row(group) for group in (root, course_level, leaf)]
    newest_rows.append(_newest_criterion_history_row(criterion))
    for newest_row in newest_rows:
        assert newest_row.history_type == "~"
        assert newest_row.archived is True
        assert newest_row.history_user == user


def test_a_group_archive_through_the_api_names_its_user_in_every_history_row(
    *, user, staff_user, now, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """Archiving a group that has learner progress records the given user on each group and rule it archives."""
    # root > Fall course level > leaf (rule on block p1, with learner progress)
    _root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    _record_learner_status(user, now, criterion)

    delete_or_archive_competency_criteria_group(course_level.pk, staff_user)

    newest_rows = [_newest_history_row(group) for group in (course_level, leaf)]
    newest_rows.append(_newest_criterion_history_row(criterion))
    for newest_row in newest_rows:
        assert newest_row.history_type == "~"
        assert newest_row.archived is True
        assert newest_row.history_user == staff_user


# The query counts below are pinned so that a change which makes a tag or taxonomy archive more expensive fails
# here. Lower them when the archive gets cheaper. A batch of two or more competencies costs
# TREE_ARCHIVE_QUERIES_PER_BATCH however many competencies and groups it holds, as long as each of its bulk writes
# fits in one statement. A lone competency is archived on its own and re-reads its root group, which is one more
# query.
TREE_ARCHIVE_QUERIES_PER_BATCH = 20
TREE_ARCHIVE_QUERIES_FOR_A_LONE_COMPETENCY = 21
TAXONOMY_ARCHIVE_FIXED_QUERIES = 6
TAG_WITH_SUB_TAGS_ARCHIVE_FIXED_QUERIES = 10


@pytest.mark.parametrize(
    ("competency_count", "tree_archive_queries"),
    [(1, TREE_ARCHIVE_QUERIES_FOR_A_LONE_COMPETENCY), (3, TREE_ARCHIVE_QUERIES_PER_BATCH)],
)
def test_a_taxonomy_archive_runs_a_pinned_number_of_queries_for_a_lone_competency_and_for_a_batch(
    *, competency_taxonomy, course_run, default_rule_profile, django_assert_num_queries, competency_count,
    tree_archive_queries,
) -> None:
    """One competency is archived on its own and three as one batch; each costs its pinned number of queries."""
    for index in range(competency_count):
        _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, f"competency-{index}")

    with django_assert_num_queries(TAXONOMY_ARCHIVE_FIXED_QUERIES + tree_archive_queries):
        delete_taxonomy(competency_taxonomy)

    assert CompetencyCriterion.objects.filter(archived=True).count() == competency_count


@pytest.mark.parametrize("sub_tag_count", [1, 2])
def test_a_tag_archive_with_sub_tags_runs_a_pinned_number_of_queries_however_many_sub_tags_it_has(
    *, competency_taxonomy, course_run, default_rule_profile, django_assert_num_queries, sub_tag_count,
) -> None:
    """Archiving a tag with its sub-tags costs the same for one sub-tag as for two."""
    # The parent and each of its sub-tags are competencies with rules, so there are sub_tag_count + 1 trees.
    parent = _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, "parent")
    for index in range(sub_tag_count):
        _make_competency_with_rules(
            competency_taxonomy, course_run, default_rule_profile, f"sub-tag-{index}", parent=parent
        )

    with django_assert_num_queries(TAG_WITH_SUB_TAGS_ARCHIVE_FIXED_QUERIES + TREE_ARCHIVE_QUERIES_PER_BATCH):
        competency_taxonomy.delete_tags([parent.value], with_subtags=True)

    assert CompetencyCriterion.objects.filter(archived=True).count() == sub_tag_count + 1


def test_a_taxonomy_with_more_competencies_than_one_batch_holds_is_archived_batch_by_batch(
    *, competency_taxonomy, course_run, default_rule_profile, django_assert_num_queries, monkeypatch,
) -> None:
    """Five competencies with a batch size of two are all archived: two batches, then the last one on its own."""
    monkeypatch.setattr(signal_handlers, "TREE_ARCHIVE_BATCH_SIZE", 2)
    for index in range(5):
        _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, f"competency-{index}")

    with django_assert_num_queries(
        TAXONOMY_ARCHIVE_FIXED_QUERIES
        + TREE_ARCHIVE_QUERIES_PER_BATCH * 2
        + TREE_ARCHIVE_QUERIES_FOR_A_LONE_COMPETENCY
    ):
        delete_taxonomy(competency_taxonomy)

    assert CompetencyCriteriaGroup.objects.filter(archived=True).count() == 15
    assert CompetencyCriterion.objects.filter(archived=True).count() == 5


@pytest.mark.parametrize(
    ("criteria_counts", "expected_tree_archive_queries"),
    [
        pytest.param(
            [1, 1, 1],
            TREE_ARCHIVE_QUERIES_PER_BATCH + TREE_ARCHIVE_QUERIES_FOR_A_LONE_COMPETENCY,
            id="the-third-competency-would-pass-the-limit-and-is-archived-on-its-own",
        ),
        pytest.param(
            [1, 3, 1],
            3 * TREE_ARCHIVE_QUERIES_FOR_A_LONE_COMPETENCY,
            id="a-competency-over-the-limit-closes-the-batch-before-and-after-it",
        ),
    ],
)
def test_a_taxonomy_archive_splits_batches_so_that_no_batch_holds_more_criteria_than_the_limit(
    *, competency_taxonomy, course_run, default_rule_profile, django_assert_num_queries, monkeypatch,
    criteria_counts, expected_tree_archive_queries,
) -> None:
    """With a limit of two criteria, a competency that would take a batch past it starts a new batch."""
    monkeypatch.setattr(signal_handlers, "TREE_ARCHIVE_BATCH_CRITERIA_LIMIT", 2)
    for index, criteria_count in enumerate(criteria_counts):
        _make_competency_with_rules(
            competency_taxonomy, course_run, default_rule_profile, f"competency-{index}", rule_count=criteria_count
        )

    with django_assert_num_queries(TAXONOMY_ARCHIVE_FIXED_QUERIES + expected_tree_archive_queries):
        delete_taxonomy(competency_taxonomy)

    assert CompetencyCriterion.objects.filter(archived=True).count() == sum(criteria_counts)


def test_a_batch_archives_the_tree_each_tag_has_under_the_lock_not_the_root_read_before_it(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """
    A batch archives the tree each of its tags has when the tags are locked.

    A root removed since the receiver read it leaves nothing to archive, and a tree created since then for the same
    tag is archived.
    """
    # competency A: the root the receiver read is gone, and a new tree exists for the same tag
    stale_root_a = CompetencyCriteriaGroup.objects.create(tag=tag)
    # Deleted through the queryset, so that the instance the receiver read keeps its primary key and tag.
    CompetencyCriteriaGroup.objects.filter(pk=stale_root_a.pk).delete()
    root_a, course_level_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion_a = make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])
    # competency B: its root is still there
    tag_b = _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, "competency-b")
    root_b = CompetencyCriteriaGroup.objects.get(tag=tag_b, parent__isnull=True)
    # competency C: its root is gone and it has no tree left
    tag_c = Tag.objects.create(taxonomy=competency_taxonomy, value="competency-c")
    stale_root_c = CompetencyCriteriaGroup.objects.create(tag=tag_c)
    CompetencyCriteriaGroup.objects.filter(pk=stale_root_c.pk).delete()

    archived_together = signal_handlers._try_to_archive_criteria_trees_together(  # pylint: disable=protected-access
        [stale_root_a, root_b, stale_root_c]
    )

    assert archived_together is True
    for group in (root_a, course_level_a, leaf_a):
        assert _archived(group) is True
    assert _criterion_archived(criterion_a) is True
    assert CompetencyCriteriaGroup.objects.filter(tag=tag_b, archived=True).count() == 3
    assert CompetencyCriterion.objects.filter(group__tag=tag_b, archived=True).count() == 1


def test_a_rule_whose_stored_payload_went_invalid_leaves_its_whole_competency_unarchived(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile, caplog,
) -> None:
    """A rule that no longer validates undoes its own competency's archive; the other competency still archives."""
    caplog.set_level(logging.INFO, logger=signal_handlers.__name__)
    # competency A: root_a > Fall course level > leaf_a (rule with a payload that stopped being valid)
    # competency B: root_b > Fall course level > leaf_b (rule)
    root_a, course_level_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion_a = make_criterion(
        group=leaf_a, object_tag=object_tag, override=(RuleType.GRADE, {"op": "gte", "value": 0.8, "scale": "percent"})
    )
    # Written past validation with update(), as a payload that was valid when it was stored.
    CompetencyCriterion.objects.filter(pk=criterion_a.pk).update(rule_payload_override={"op": "gt", "value": 75})
    tag_b = _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, "competency-b")
    lock_object_tags_for_deletion([object_tag.pk])
    history_a = _history_count("CompetencyCriteriaGroup", [root_a.pk, course_level_a.pk, leaf_a.pk])

    _archive_tags_through_the_taxonomy(competency_taxonomy, tag, tag_b)

    assert _archived(root_a) is False
    assert _archived(course_level_a) is False
    assert _archived(leaf_a) is False
    assert _criterion_archived(criterion_a) is False
    assert _history_count("CompetencyCriteriaGroup", [root_a.pk, course_level_a.pk, leaf_a.pk]) == history_a
    assert CompetencyCriteriaGroup.objects.filter(tag=tag_b, archived=True).count() == 3
    assert CompetencyCriterion.objects.filter(group__tag=tag_b, archived=True).count() == 1
    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warning.getMessage() == (
        f"Group cleanup failed after Tag {tag.pk} archived; CompetencyCriteriaGroup left in place: {root_a.pk}"
    )
    batch_failure_records = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and record.name == signal_handlers.__name__
    ]
    assert len(batch_failure_records) == 1


def test_a_bulk_archive_of_a_row_that_is_gone_fails_and_leaves_no_history_row(
    *, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """A row deleted after it was read makes the bulk archive fail and leaves no history row."""
    _root, _course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    CompetencyCriterion.objects.filter(pk=criterion.pk).delete()
    history_after_the_delete = _history_count("CompetencyCriterion", [criterion.pk])

    expected_message = f"Archived 0 of 1 CompetencyCriterion rows; ids not found afterwards: [{criterion.pk}]"
    with pytest.raises(DatabaseError, match=re.escape(expected_message)):
        with transaction.atomic():
            _bulk_archive_with_history(CompetencyCriterion, [criterion], None)

    assert _history_count("CompetencyCriterion", [criterion.pk]) == history_after_the_delete


def test_a_bulk_archive_given_the_same_instance_twice_archives_it_once(
    *, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """An instance passed twice is archived once, with one history row."""
    _root, _course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    criterion_history = _history_count("CompetencyCriterion", [criterion.pk])

    _bulk_archive_with_history(CompetencyCriterion, [criterion, criterion], None)

    assert criterion.archived is True
    assert _criterion_archived(criterion) is True
    assert _history_count("CompetencyCriterion", [criterion.pk]) == criterion_history + 1


def test_a_batch_that_fails_after_writing_its_groups_leaves_the_failing_competency_as_it_was(
    *, competency_taxonomy, course_run, default_rule_profile, caplog, monkeypatch,
) -> None:
    """
    The batch's savepoint undoes the groups it wrote before one competency's rules failed.

    That competency is left as it was, with no history row. The other two are archived, each row written once.
    """
    caplog.set_level(logging.INFO, logger=signal_handlers.__name__)
    failing_tag, *other_tags = [
        _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, f"competency-{index}")
        for index in range(3)
    ]
    failing_root = CompetencyCriteriaGroup.objects.get(tag=failing_tag, parent__isnull=True)
    failing_group_ids = list(CompetencyCriteriaGroup.objects.filter(tag=failing_tag).values_list("pk", flat=True))
    failing_criterion = CompetencyCriterion.objects.get(group__tag=failing_tag)
    other_group_ids = list(CompetencyCriteriaGroup.objects.filter(tag__in=other_tags).values_list("pk", flat=True))
    other_criterion_ids = list(
        CompetencyCriterion.objects.filter(group__tag__in=other_tags).values_list("pk", flat=True)
    )
    failing_group_history = _history_count("CompetencyCriteriaGroup", failing_group_ids)
    failing_criterion_history = _history_count("CompetencyCriterion", [failing_criterion.pk])
    other_group_history = _history_count("CompetencyCriteriaGroup", other_group_ids)
    other_criterion_history = _history_count("CompetencyCriterion", other_criterion_ids)

    def _fail_to_write_the_criterion_of_the_failing_competency(model, instances_to_archive, user):
        # The groups are written before the criteria, so this fails after the batch has written its groups.
        criterion_ids = {instance.pk for instance in instances_to_archive}
        if model is CompetencyCriterion and failing_criterion.pk in criterion_ids:
            raise RuntimeError("boom")
        return _bulk_archive_with_history(model, instances_to_archive, user)

    monkeypatch.setattr(cbe_api, "_bulk_archive_with_history", _fail_to_write_the_criterion_of_the_failing_competency)

    delete_taxonomy(competency_taxonomy)

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=failing_group_ids, archived=True).exists()
    assert _criterion_archived(failing_criterion) is False
    assert _history_count("CompetencyCriteriaGroup", failing_group_ids) == failing_group_history
    assert _history_count("CompetencyCriterion", [failing_criterion.pk]) == failing_criterion_history
    assert CompetencyCriteriaGroup.objects.filter(pk__in=other_group_ids, archived=True).count() == 6
    assert CompetencyCriterion.objects.filter(pk__in=other_criterion_ids, archived=True).count() == 2
    assert _history_count("CompetencyCriteriaGroup", other_group_ids) == other_group_history + 6
    assert _history_count("CompetencyCriterion", other_criterion_ids) == other_criterion_history + 2
    records = [record for record in caplog.records if record.name == signal_handlers.__name__]
    assert [record.levelno for record in records] == [logging.INFO, logging.WARNING]
    assert records[1].getMessage() == (
        f"Group cleanup failed after Taxonomy {competency_taxonomy.pk} archived; "
        f"CompetencyCriteriaGroup left in place: {failing_root.pk}"
    )


def test_a_lock_error_in_a_batch_is_not_swallowed_and_not_retried(
    *, competency_taxonomy, course_run, default_rule_profile, monkeypatch,
) -> None:
    """A database OperationalError in a batch propagates at once; the competencies are not archived one at a time."""
    for index in range(2):
        _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, f"competency-{index}")
    call_count = 0

    def _deadlock(*_args, **_kwargs):
        nonlocal call_count
        call_count += 1
        raise OperationalError("Deadlock found")

    monkeypatch.setattr(signal_handlers, "_archive_competency_criteria_subtree", _deadlock)

    with pytest.raises(OperationalError):
        delete_taxonomy(competency_taxonomy)

    assert call_count == 1
    assert CompetencyTaxonomy.objects.get(pk=competency_taxonomy.pk).archived is False
    assert not CompetencyCriteriaGroup.objects.filter(archived=True).exists()


def test_a_lone_failing_competency_is_tried_once_and_logs_only_the_warning(
    *, competency_taxonomy, tag, course_run, object_tag, caplog,
) -> None:
    """A batch of one skips the batch attempt, so the failing competency is tried once and only warned about."""
    caplog.set_level(logging.INFO, logger=signal_handlers.__name__)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(
        group=leaf, object_tag=object_tag, override=(RuleType.GRADE, {"op": "gte", "value": 0.8, "scale": "percent"})
    )
    # Written past validation with update(), as a payload that was valid when it was stored.
    CompetencyCriterion.objects.filter(pk=criterion.pk).update(rule_payload_override={"op": "gt", "value": 75})
    lock_object_tags_for_deletion([object_tag.pk])

    _archive_tags_through_the_taxonomy(competency_taxonomy, tag)

    for group in (root, course_level, leaf):
        assert _archived(group) is False
    assert _criterion_archived(criterion) is False
    [record] = [record for record in caplog.records if record.name == signal_handlers.__name__]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"Group cleanup failed after Tag {tag.pk} archived; CompetencyCriteriaGroup left in place: {root.pk}"
    )


def test_a_bulk_archive_longer_than_the_row_limit_is_split_into_several_statements(
    *, competency_taxonomy, course_run, default_rule_profile, monkeypatch,
) -> None:
    """Five rows with a limit of two rows a statement are written by three UPDATEs and three history INSERTs."""
    monkeypatch.setattr(cbe_api, "_BULK_ARCHIVE_STATEMENT_ROW_LIMIT", 2)
    competency_tag = _make_competency_with_rules(
        competency_taxonomy, course_run, default_rule_profile, "competency-a", rule_count=5
    )
    criteria = list(CompetencyCriterion.objects.filter(group__tag=competency_tag).order_by("pk"))
    criterion_ids = [criterion.pk for criterion in criteria]
    criterion_history = _history_count("CompetencyCriterion", criterion_ids)

    with CaptureQueriesContext(connection) as captured_queries:
        _bulk_archive_with_history(CompetencyCriterion, criteria, None)

    statements = [captured_query["sql"] for captured_query in captured_queries]
    assert len([statement for statement in statements if statement.startswith("UPDATE")]) == 3
    assert len([statement for statement in statements if statement.startswith("INSERT")]) == 3
    assert CompetencyCriterion.objects.filter(pk__in=criterion_ids, archived=True).count() == 5
    assert _history_count("CompetencyCriterion", criterion_ids) == criterion_history + 5


def test_trees_archived_one_at_a_time_are_archived_in_tag_order(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile, monkeypatch,
) -> None:
    """With a batch size of one, each competency is archived on its own, in the order of the tags."""
    monkeypatch.setattr(signal_handlers, "TREE_ARCHIVE_BATCH_SIZE", 1)
    # The second competency's tree is created first, so that its groups have the lower primary keys while its tag
    # has the higher one. Only the ordering by tag makes the first competency's tree the first one written.
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Other Competency")
    root_b, course_level_b, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    root_a, course_level_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    object_tag_b = make_object_tag(competency_taxonomy, tag_b, THIRD_OBJECT_ID)
    make_criterion(group=leaf_b, object_tag=object_tag_b, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk, object_tag_b.pk])

    delete_taxonomy(competency_taxonomy)

    for group in (root_a, course_level_a, leaf_a, root_b, course_level_b, leaf_b):
        assert _archived(group) is True
    assert _newest_history_row(root_a).history_id < _newest_history_row(root_b).history_id


def test_the_criteria_of_a_batch_are_written_in_tag_order(
    *, competency_taxonomy, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """A batch writes the criterion of the lower tag first, though the criterion of the higher tag has the lower key."""
    # Competency B is made first, so that its criterion has the lower primary key while its tag has the higher id.
    _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, "competency-b")
    _root_a, _course_level_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion_a = make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])
    criterion_b = CompetencyCriterion.objects.exclude(pk=criterion_a.pk).get()

    delete_taxonomy(competency_taxonomy)

    assert _newest_criterion_history_row(criterion_a).history_id < _newest_criterion_history_row(criterion_b).history_id


def test_a_batch_locks_its_tag_rows_before_its_object_tag_rows(
    *, competency_taxonomy, course_run, default_rule_profile,
) -> None:
    """The first statement of a batch that reads the Tag table comes before the first that reads the ObjectTag table."""
    tag_a = _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, "competency-a")
    tag_b = _make_competency_with_rules(competency_taxonomy, course_run, default_rule_profile, "competency-b")
    root_groups_in_tag_order = [
        CompetencyCriteriaGroup.objects.get(tag=competency_tag, parent__isnull=True)
        for competency_tag in sorted([tag_a, tag_b], key=lambda competency_tag: competency_tag.pk)
    ]
    from_tag_table = f"FROM {connection.ops.quote_name(Tag._meta.db_table)}"
    from_object_tag_table = f"FROM {connection.ops.quote_name(ObjectTag._meta.db_table)}"

    with CaptureQueriesContext(connection) as captured_queries:
        archived_together = _try_to_archive_criteria_trees_together(root_groups_in_tag_order)

    statements = [captured_query["sql"] for captured_query in captured_queries]
    selects = [(index, statement) for index, statement in enumerate(statements) if statement.startswith("SELECT")]
    first_tag_read = next(index for index, statement in selects if from_tag_table in statement)
    first_object_tag_read = next(index for index, statement in selects if from_object_tag_table in statement)
    assert archived_together is True
    assert first_tag_read < first_object_tag_read


def test_a_lone_tree_archive_archives_the_tree_the_tag_has_under_the_lock_not_the_root_read_before_it(
    *, tag, course_run, object_tag, default_rule_profile,
) -> None:
    """A root removed since the receiver read it does not stop the archive of the tree created for the tag since."""
    stale_root = CompetencyCriteriaGroup.objects.create(tag=tag)
    # Deleted through the queryset, so that the instance keeps its primary key.
    CompetencyCriteriaGroup.objects.filter(pk=stale_root.pk).delete()
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])

    _archive_criteria_tree(stale_root.pk, tag.pk, "test")

    for group in (root, course_level, leaf):
        assert _archived(group) is True
    assert _criterion_archived(criterion) is True


def test_a_failed_lone_tree_archive_warns_about_the_root_under_the_lock_not_the_root_read_before_it(
    *, tag, course_run, object_tag, caplog,
) -> None:
    """The warning names the group left in place, which is the root read under the lock."""
    stale_root = CompetencyCriteriaGroup.objects.create(tag=tag)
    CompetencyCriteriaGroup.objects.filter(pk=stale_root.pk).delete()
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(
        group=leaf, object_tag=object_tag, override=(RuleType.GRADE, {"op": "gte", "value": 0.8, "scale": "percent"})
    )
    # Written past validation with update(), as a payload that was valid when it was stored.
    CompetencyCriterion.objects.filter(pk=criterion.pk).update(rule_payload_override={"op": "gt", "value": 75})
    lock_object_tags_for_deletion([object_tag.pk])

    _archive_criteria_tree(stale_root.pk, tag.pk, "test")

    for group in (root, course_level, leaf):
        assert _archived(group) is False
    assert _criterion_archived(criterion) is False
    [record] = [record for record in caplog.records if record.name == signal_handlers.__name__]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == f"Group cleanup failed after test; CompetencyCriteriaGroup left in place: {root.pk}"
