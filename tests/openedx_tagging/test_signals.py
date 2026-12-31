"""
Tests for the signals that tagging sends when it archives associations, tags, or taxonomies.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

from django.test import TestCase

from openedx_tagging import api
from openedx_tagging.models import ObjectTag, Tag, Taxonomy
from openedx_tagging.signals import object_tags_archived, tags_archived, taxonomies_archived

from .utils import OBJECT_IDS_TASK_PATCH_TARGET, concurrent_write, received


class TestObjectTagsArchived(TestCase):
    """
    Tests for ``object_tags_archived``.
    """

    def setUp(self) -> None:
        super().setUp()
        self.taxonomy = api.create_taxonomy("Free text", allow_free_text=True)

    def _create_object_tag_on_obj(self, value: str, *, locked: bool = False, archived: bool = False) -> ObjectTag:
        return ObjectTag.objects.create(
            object_id="obj",
            taxonomy=self.taxonomy,
            _value=value,
            deletion_locked=locked,
            archived=archived,
        )

    def test_object_tags_archived_sent_once_with_newly_archived_ids_only(self) -> None:
        locked = self._create_object_tag_on_obj("locked", locked=True)
        self._create_object_tag_on_obj("already archived", locked=True, archived=True)
        self._create_object_tag_on_obj("unlocked")

        with received(object_tags_archived, sender=ObjectTag) as calls:
            api.delete_object_tags("obj")

        assert len(calls) == 1
        assert calls[0]["object_tag_ids"] == [locked.pk]
        assert calls[0]["sender"] is ObjectTag

    def test_object_tags_archived_not_sent_when_nothing_newly_archived(self) -> None:
        self._create_object_tag_on_obj("unlocked")
        with received(object_tags_archived) as calls:
            api.delete_object_tags("obj")
        assert not calls

        self._create_object_tag_on_obj("already archived", locked=True, archived=True)
        with received(object_tags_archived) as calls:
            api.delete_object_tags("obj")
        assert not calls

    def test_signal_sent_after_the_hard_delete(self) -> None:
        self._create_object_tag_on_obj("locked", locked=True)
        unlocked = self._create_object_tag_on_obj("unlocked")
        unlocked_row_existed_when_signal_was_sent: list[bool] = []

        def record_whether_unlocked_row_still_exists(**kwargs: Any) -> None:
            unlocked_row_existed_when_signal_was_sent.append(ObjectTag.objects.filter(pk=unlocked.pk).exists())

        object_tags_archived.connect(
            record_whether_unlocked_row_still_exists, weak=False, dispatch_uid="test-after-delete"
        )
        try:
            api.delete_object_tags("obj")
        finally:
            object_tags_archived.disconnect(
                record_whether_unlocked_row_still_exists, dispatch_uid="test-after-delete"
            )

        assert unlocked_row_existed_when_signal_was_sent == [False]


class TestTagsArchived(TestCase):
    """
    Tests for ``tags_archived``.
    """

    def setUp(self) -> None:
        super().setUp()
        self.taxonomy = api.create_taxonomy("Closed")
        for value in ("locked", "other", "plain"):
            api.add_tag_to_taxonomy(self.taxonomy, value)

    def _tag_object_and_deletion_lock_its_object_tag(self, value: str) -> None:
        api.tag_object("locked-object", self.taxonomy, [value])
        api.lock_object_tags_for_deletion([ObjectTag.objects.get(object_id="locked-object", tag__value=value).pk])

    def test_tags_archived_sent_once_with_newly_archived_ids_only(self) -> None:
        self._tag_object_and_deletion_lock_its_object_tag("locked")
        self._tag_object_and_deletion_lock_its_object_tag("other")
        api.delete_tags_from_taxonomy(self.taxonomy, ["other"], with_subtags=False)  # Archives "other" ahead of time
        locked_pk = self.taxonomy.tag_set.get(value="locked").pk

        with received(tags_archived, sender=Tag) as calls:
            api.delete_tags_from_taxonomy(self.taxonomy, ["locked", "other"], with_subtags=False)

        assert len(calls) == 1
        assert calls[0]["tag_ids"] == [locked_pk]
        assert calls[0]["sender"] is Tag

    def test_tags_archived_not_sent_when_nothing_is_archived(self) -> None:
        with received(tags_archived) as calls:
            api.delete_tags_from_taxonomy(self.taxonomy, ["plain"], with_subtags=False)
        assert not calls

    def test_tags_archived_sent_once_across_a_concurrent_write_retry(self) -> None:
        self._tag_object_and_deletion_lock_its_object_tag("locked")
        locked = self.taxonomy.tag_set.get(value="locked")

        def add_sub_tag() -> None:
            Tag.objects.get_or_create(taxonomy=self.taxonomy, value="Kid", parent=locked)

        with received(tags_archived) as calls:
            with concurrent_write(Tag, add_sub_tag, "update"):
                api.delete_tags_from_taxonomy(self.taxonomy, ["locked"], with_subtags=True)

        assert [call["tag_ids"] for call in calls] == [[locked.pk]]
        assert not Tag.objects.filter(taxonomy=self.taxonomy, value="Kid").exists()


class TestTaxonomiesArchived(TestCase):
    """
    Tests for ``taxonomies_archived``.
    """

    def _create_taxonomy_with_a_deletion_locked_object_tag(self) -> Taxonomy:
        """Return a taxonomy with a deletion-locked association, so that deleting it archives it."""
        taxonomy = api.create_taxonomy("Closed")
        api.add_tag_to_taxonomy(taxonomy, "locked")
        api.tag_object("locked-object", taxonomy, ["locked"])
        api.lock_object_tags_for_deletion([ObjectTag.objects.get(object_id="locked-object").pk])
        return taxonomy

    def test_taxonomies_archived_sent_once_and_only_on_change(self) -> None:
        taxonomy = self._create_taxonomy_with_a_deletion_locked_object_tag()

        with received(taxonomies_archived, sender=Taxonomy) as calls:
            api.delete_taxonomy(taxonomy)

            assert len(calls) == 1
            assert calls[0]["taxonomy_ids"] == [taxonomy.pk]
            assert calls[0]["sender"] is Taxonomy

            api.delete_taxonomy(taxonomy)

        assert len(calls) == 1
        assert taxonomy.archived is True

    def test_taxonomies_archived_not_sent_when_the_taxonomy_is_deleted(self) -> None:
        taxonomy = api.create_taxonomy("Unlocked")

        with received(taxonomies_archived) as calls:
            api.delete_taxonomy(taxonomy)

        assert not calls
        assert not Taxonomy.objects.filter(pk=taxonomy.pk).exists()

    @patch(OBJECT_IDS_TASK_PATCH_TARGET)
    def test_receiver_error_rolls_back_the_archive_and_queues_nothing(self, mock_delay) -> None:
        taxonomy = self._create_taxonomy_with_a_deletion_locked_object_tag()

        def failing_receiver(**kwargs: Any) -> None:
            raise RuntimeError("receiver failed")

        taxonomies_archived.connect(failing_receiver, weak=False, dispatch_uid="test-failing")
        try:
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(RuntimeError):
                    api.delete_taxonomy(taxonomy)
        finally:
            taxonomies_archived.disconnect(failing_receiver, dispatch_uid="test-failing")

        assert Taxonomy.objects.get(pk=taxonomy.pk).archived is False
        assert taxonomy.archived is False
        assert mock_delay.call_count == 0

    def test_the_signal_is_sent_after_the_objects_to_notify_are_read(self) -> None:
        taxonomy = self._create_taxonomy_with_a_deletion_locked_object_tag()

        # Stands in for a receiver in another app, such as the CBE one, which can't be imported here. Like that
        # receiver, it archives the taxonomy's object tags when the signal arrives.
        def stand_in_for_a_receiver_that_archives_the_object_tags(**kwargs: Any) -> None:
            ObjectTag.objects.filter(taxonomy_id=taxonomy.pk).update(archived=True)

        taxonomies_archived.connect(
            stand_in_for_a_receiver_that_archives_the_object_tags, weak=False, dispatch_uid="test-archiving"
        )
        try:
            with patch.object(api, "queue_content_object_associations_changed") as queue:
                api.delete_taxonomy(taxonomy)
        finally:
            taxonomies_archived.disconnect(
                stand_in_for_a_receiver_that_archives_the_object_tags, dispatch_uid="test-archiving"
            )

        # The list of objects was read before the stand-in archived the object tag. Had the stand-in run first, the
        # list would be empty.
        queue.assert_called_once_with(["locked-object"])
