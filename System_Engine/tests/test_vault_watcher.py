from pathlib import Path
from unittest.mock import MagicMock


import core.vault_utils as vault_utils
from watchers.vault_watcher import VaultWatcher


class FakeEvent:
    def __init__(self, path: Path):
        self.is_directory = False
        self.src_path = str(path)


class TestVaultWatcherReadingIndex:
    def test_reading_index_is_watched_but_not_indexed(self, monkeypatch, tmp_path):
        reading_index = tmp_path / "ReadingIndex.md"
        reading_index.write_text("# ReadingIndex\n", encoding="utf-8")

        rag = MagicMock()
        watcher = VaultWatcher(rag)
        mock_update = MagicMock()

        monkeypatch.setattr(vault_utils, "READING_INDEX_FILE", reading_index)
        monkeypatch.setattr("watchers.vault_watcher.global_busy_state.is_busy", lambda: False)
        monkeypatch.setattr("core.vault_utils.update_wiki_index", mock_update)

        assert watcher._should_watch(reading_index) is True
        assert watcher._should_index(reading_index) is False
        assert watcher._should_refresh_index_only(reading_index) is True

        watcher._process_modification(reading_index, "ReadingIndex")

        mock_update.assert_called_once_with(reading_index, "ReadingIndex")
        rag.add_document.assert_not_called()

    def test_reading_index_modified_uses_fast_refresh_delay(self, monkeypatch, tmp_path):
        reading_index = tmp_path / "ReadingIndex.md"
        reading_index.write_text("# ReadingIndex\n", encoding="utf-8")

        watcher = VaultWatcher(MagicMock())
        mock_schedule = MagicMock()

        monkeypatch.setattr(vault_utils, "READING_INDEX_FILE", reading_index)
        monkeypatch.setattr(watcher, "_schedule_process", mock_schedule)

        watcher.on_modified(FakeEvent(reading_index))

        mock_schedule.assert_called_once_with(reading_index, "ReadingIndex", delay=2.0)

    def test_reading_index_deleted_refreshes_without_rag_delete(self, monkeypatch, tmp_path):
        reading_index = tmp_path / "ReadingIndex.md"
        rag = MagicMock()
        watcher = VaultWatcher(rag)
        mock_update = MagicMock()

        monkeypatch.setattr(vault_utils, "READING_INDEX_FILE", reading_index)
        monkeypatch.setattr("core.vault_utils.update_wiki_index", mock_update)

        watcher.on_deleted(FakeEvent(reading_index))

        mock_update.assert_called_once_with(reading_index, "ReadingIndex", sync_reading_index=True)
        rag.delete_document.assert_not_called()

    def test_deletion_retries_instead_of_running_without_lock(self, monkeypatch, tmp_path):
        rag = MagicMock()
        watcher = VaultWatcher(rag)

        monkeypatch.setattr("watchers.vault_watcher.global_busy_state.try_set_busy", lambda: False)

        try:
            watcher._process_deletion("Article L")

            # Lock unavailable: RAG must NOT be touched; a retry must be scheduled.
            rag.delete_document.assert_not_called()
            assert "del::Article L" in watcher._timers
        finally:
            for timer in watcher._timers.values():
                timer.cancel()

    def test_deletion_does_not_expire_while_long_ingest_holds_lock(self, monkeypatch, tmp_path):
        rag = MagicMock()
        watcher = VaultWatcher(rag)

        monkeypatch.setattr("watchers.vault_watcher.global_busy_state.try_set_busy", lambda: False)

        try:
            for _ in range(11):
                watcher._process_deletion("Article L")

            rag.delete_document.assert_not_called()
            assert "del::Article L" in watcher._timers
        finally:
            for timer in watcher._timers.values():
                timer.cancel()

    def test_atomic_replace_reindexes_instead_of_deleting(self, monkeypatch, tmp_path):
        page = tmp_path / "Article L.md"
        page.write_text("replacement", encoding="utf-8")
        rag = MagicMock()
        watcher = VaultWatcher(rag)
        schedule = MagicMock()
        monkeypatch.setattr(watcher, "_schedule_process", schedule)

        watcher._process_deletion("Article L", page)

        rag.delete_document.assert_not_called()
        schedule.assert_called_once_with(page, "Article L", delay=2.0)

    def test_true_deletion_removes_rag_entry(self, monkeypatch, tmp_path):
        missing_page = tmp_path / "Article L.md"
        rag = MagicMock()
        watcher = VaultWatcher(rag)
        mock_update = MagicMock()
        monkeypatch.setattr("watchers.vault_watcher.global_busy_state.try_set_busy", lambda: True)
        monkeypatch.setattr("watchers.vault_watcher.global_busy_state.set_busy", MagicMock())
        monkeypatch.setattr("core.vault_utils.update_wiki_index", mock_update)

        watcher._process_deletion("Article L", missing_page)

        rag.delete_document.assert_called_once_with("Article L")
        mock_update.assert_called_once_with(sync_reading_index=True)

    def test_regular_file_deleted_syncs_reading_index(self, monkeypatch, tmp_path):
        regular_file = tmp_path / "Article L.md"
        rag = MagicMock()
        watcher = VaultWatcher(rag)
        mock_update = MagicMock()

        monkeypatch.setattr(vault_utils, "PAGES_DIR", tmp_path)
        monkeypatch.setattr(vault_utils, "NOTES_DIR", tmp_path)
        monkeypatch.setattr(watcher, "_should_watch", lambda x: True)
        monkeypatch.setattr("core.vault_utils.update_wiki_index", mock_update)

        watcher.on_deleted(FakeEvent(regular_file))

        rag.delete_document.assert_called_once_with("Article L")
        mock_update.assert_called_once_with(sync_reading_index=True)


def test_rag_sync_uses_persisted_snapshot_after_tag_enrichment(monkeypatch, tmp_path):
    page = tmp_path / "Article.md"
    original = "---\ntags: [人工智慧]\n---\n\nKeep this body.\n"
    page.write_text(original, encoding="utf-8")
    rag = MagicMock()
    watcher = VaultWatcher(rag)
    monkeypatch.setattr("core.config.PAGES_DIR", tmp_path)
    monkeypatch.setattr("core.config.TAG_MAP_FILE", tmp_path / "tags.json")
    monkeypatch.setattr("core.tag_manager.TagManager.get_equivalent", lambda *_: "ai")
    monkeypatch.setattr("core.vault_utils.update_wiki_index", MagicMock())
    monkeypatch.setattr("watchers.vault_watcher.global_busy_state.try_set_busy", lambda: True)
    monkeypatch.setattr("watchers.vault_watcher.global_busy_state.set_busy", MagicMock())

    # Exercise the successful write and a failure before the file was changed.
    for write_failure in (False, True):
        page.write_text(original, encoding="utf-8")
        rag.reset_mock()
        if write_failure:
            monkeypatch.setattr(
                watcher, "_update_file_tags", MagicMock(side_effect=OSError("disk"))
            )
        watcher._process_modification(page, "Article")
        expected_tags = ["人工智慧"] if write_failure else ["ai"]
        assert (page.read_text(encoding="utf-8") == original) == write_failure
        rag.add_document.assert_called_once_with(
            page, "Article", page.read_text(encoding="utf-8"), tags=expected_tags
        )
