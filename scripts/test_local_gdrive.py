import pytest
import tempfile
import os
from unittest import mock

import local_gdrive

@pytest.fixture
def temp_db_path():
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        db_path = tf.name
    yield db_path
    os.remove(db_path)

def test_drive_cache_init(temp_db_path):
    with local_gdrive.DriveCache(temp_db_path) as cache:
        assert cache.conn is not None
        assert cache.cursor is not None

def test_upsert_item_and_get(temp_db_path):
    with local_gdrive.DriveCache(temp_db_path) as cache:
        item = {
            'id': '123',
            'version': 1,
            'name': 'test_file.txt',
            'mimeType': 'text/plain',
            'parents': ['folder1'],
            'modifiedTime': '2023-01-01T00:00:00Z',
            'size': 100,
            'trashed': False,
            'owner': 1,
            'md5Checksum': 'md5',
        }
        cache.upsert_item(item)
        fetched = cache.get_item('123')
        assert fetched is not None
        assert fetched['name'] == 'test_file.txt'
        assert fetched['mimeType'] == 'text/plain'
        assert fetched['parents'] == ['folder1']

def test_upsert_shortcut(temp_db_path):
    with local_gdrive.DriveCache(temp_db_path) as cache:
        item = {
            'id': 'shortcut123',
            'version': 1,
            'name': 'shortcut_file',
            'mimeType': 'application/vnd.google-apps.shortcut',
            'shortcutDetails': {
                'targetId': 'real123',
                'targetMimeType': 'text/plain'
            },
            'parents': ['folder1'],
            'modifiedTime': '2023-01-01T00:00:00Z',
            'size': 0,
            'trashed': False,
            'owner': 1,
        }
        cache.upsert_item(item)
        fetched = cache.get_item('shortcut123')
        assert fetched is not None
        assert fetched['mimeType'] == 'application/vnd.google-apps.shortcut'
        assert 'shortcutDetails' in fetched
        assert fetched['shortcutDetails']['targetId'] == 'real123'
        assert fetched['shortcutDetails']['targetMimeType'] == 'text/plain'

def test_get_subfolders(temp_db_path):
    with local_gdrive.DriveCache(temp_db_path) as cache:
        folder = {
            'id': 'folder123',
            'version': 1,
            'name': 'Subfolder',
            'mimeType': 'application/vnd.google-apps.folder',
            'parents': ['root1'],
            'modifiedTime': '2023-01-01T00:00:00Z',
            'size': 0,
            'trashed': False,
            'owner': 1,
        }
        cache.upsert_item(folder)
        subfolders = cache.get_subfolders('root1')
        assert len(subfolders) == 1
        assert subfolders[0]['id'] == 'folder123'

@mock.patch('gdrive_base.trash_drive_file')
def test_trash_file(mock_trash, temp_db_path):
    with local_gdrive.DriveCache(temp_db_path) as cache:
        item = {
            'id': 'file_to_trash',
            'version': 1,
            'name': 'trash.txt',
            'mimeType': 'text/plain',
            'parents': ['folder1'],
            'modifiedTime': '2023-01-01T00:00:00Z',
            'size': 100,
            'trashed': False,
            'owner': 1,
        }
        cache.upsert_item(item)
        assert cache.get_item('file_to_trash') is not None
        
        cache.trash_file('file_to_trash')
        
        mock_trash.assert_called_once_with('file_to_trash')
        assert cache.get_item('file_to_trash') is None
        assert cache.get_trashed_item('file_to_trash') is not None


MD5_A = 'a' * 32
MD5_B = 'b' * 32


def _make_item(**overrides):
    base = {
        'id': 'file1',
        'version': 1,
        'name': 'doc.pdf',
        'mimeType': 'application/pdf',
        'parents': ['folder1'],
        'modifiedTime': '2026-03-15T10:00:00Z',
        'size': 123,
        'trashed': False,
        'owner': 1,
        'md5Checksum': MD5_A,
    }
    base.update(overrides)
    return base


def _seed_cached_file(cache, item, content=b'hello'):
    path = cache.get_cache_path_for_file(item)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_move_to_trash_creates_parent_dirs_and_respects_siblings(temp_db_path, tmp_path):
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(temp_db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        item1 = _make_item(id='f1', name='one.pdf', md5Checksum=MD5_A)
        item2 = _make_item(id='f2', name='two.pdf', md5Checksum=MD5_A)
        cache.upsert_item(item1)
        cache.upsert_item(item2)
        cached = _seed_cached_file(cache, item1, b'shared-bytes')

        # Trashing f1 while sibling f2 shares MD5_A must leave cached file in place.
        cache._move_to_trash('f1', trashed_time='2026-04-02T00:00:00Z')
        assert cached.exists()
        assert not (cache_dir / 'trash' / '2026' / '04' / 'one.pdf').exists()

        # Trashing f2 (last copy) creates trash/2026/04 and moves the cached file.
        cache._move_to_trash('f2', trashed_time='2026-04-02T00:00:00Z')
        trashed_path = cache_dir / 'trash' / '2026' / '04' / 'two.pdf'
        assert not cached.exists()
        assert trashed_path.is_file()
        assert trashed_path.read_bytes() == b'shared-bytes'


def test_upsert_trashed_moves_cached_file_and_untrash_restores_it(temp_db_path, tmp_path):
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(temp_db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        item = _make_item(id='f1', name='notes.pdf', modifiedTime='2026-05-10T12:00:00Z')
        cache.upsert_item(item)
        cached = _seed_cached_file(cache, item, b'pdf-data')

        # Drive Changes API sends trashed=True via _upsert_item (not removed=True).
        trashed_item = _make_item(
            id='f1',
            version='2',
            name='notes.pdf',
            modifiedTime='2026-05-11T12:00:00Z',
            trashed=True,
        )
        cache.upsert_item(trashed_item)

        expected_trash = cache_dir / 'trash' / '2026' / '05' / 'notes.pdf'
        assert not cached.exists()
        assert expected_trash.is_file()
        assert cache.get_cache_path_for_file(cache.get_trashed_item('f1')) == expected_trash

        # Restoring from trash moves the cached file back to the active cache.
        restored_item = _make_item(
            id='f1',
            version='3',
            name='notes.pdf',
            modifiedTime='2026-05-12T12:00:00Z',
            trashed=False,
        )
        cache.upsert_item(restored_item)
        assert not expected_trash.exists()
        assert cached.is_file()
        assert cached.read_bytes() == b'pdf-data'


def test_permanent_delete_after_upsert_trash_relocates_cache_month(temp_db_path, tmp_path):
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(temp_db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        item = _make_item(id='f1', name='old.pdf', modifiedTime='2026-05-10T12:00:00Z')
        cache.upsert_item(item)
        _seed_cached_file(cache, item, b'old-data')

        cache.upsert_item(_make_item(id='f1', version=2, name='old.pdf', modifiedTime='2026-05-10T12:00:00Z', trashed=True))
        may_path = cache_dir / 'trash' / '2026' / '05' / 'old.pdf'
        assert may_path.is_file()

        # Later permanent deletion sets trashed_time in the next month.
        cache._move_to_trash('f1', trashed_time='2026-06-10T12:00:00Z')
        june_path = cache_dir / 'trash' / '2026' / '06' / 'old.pdf'
        assert not may_path.exists()
        assert june_path.is_file()
        assert cache.get_cache_path_for_file(cache.get_trashed_item('f1')) == june_path


def test_upsert_evicts_stale_gdoc_and_gsheet_exports(temp_db_path, tmp_path):
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(temp_db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        gdoc = _make_item(
            id='gdoc1',
            version='10',
            name='Essay',
            mimeType='application/vnd.google-apps.document',
            md5Checksum=None,
        )
        gsheet = _make_item(
            id='gsheet1',
            version='4',
            name='Catalog',
            mimeType='application/vnd.google-apps.spreadsheet',
            md5Checksum=None,
        )
        cache.upsert_item(gdoc)
        cache.upsert_item(gsheet)
        old_doc_path = _seed_cached_file(cache, gdoc, b'docx-v10')
        old_sheet_path = _seed_cached_file(cache, gsheet, b'xlsx-v4')

        # Bumping version should evict the old exports.
        cache.upsert_item({**gdoc, 'version': '11'})
        cache.upsert_item({**gsheet, 'version': '5'})
        assert not old_doc_path.exists()
        assert not old_sheet_path.exists()


def test_upsert_guards_eviction_on_version(temp_db_path, tmp_path):
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(temp_db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        newer = _make_item(id='f1', version=5, md5Checksum=MD5_B)
        cache.upsert_item(newer)
        newer_path = _seed_cached_file(cache, newer, b'v5-bytes')

        # Stale metadata (version <= 5) must neither overwrite DB nor evict cached file.
        stale = _make_item(id='f1', version='4', md5Checksum=MD5_A)
        cache.upsert_item(stale)
        assert cache.get_item('f1')['md5Checksum'] == MD5_B
        assert newer_path.is_file()

        # Newer version evicts old cached file.
        newest = _make_item(id='f1', version='6', md5Checksum=MD5_A)
        cache.upsert_item(newest)
        assert cache.get_item('f1')['md5Checksum'] == MD5_A
        assert not newer_path.exists()


def test_upsert_renames_cached_file_on_extension_change(temp_db_path, tmp_path):
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(temp_db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        item = _make_item(id='f1', version=1, name='book.jpeg', mimeType='image/jpeg', md5Checksum=MD5_A)
        cache.upsert_item(item)
        old_path = _seed_cached_file(cache, item, b'img-bytes')

        renamed = _make_item(id='f1', version=2, name='book.jpg', mimeType='image/jpeg', md5Checksum=MD5_A)
        cache.upsert_item(renamed)
        new_path = cache.get_cache_path_for_file(renamed)
        assert not old_path.exists()
        assert new_path is not None and new_path.is_file()
        assert new_path.read_bytes() == b'img-bytes'


@mock.patch('gdrive_base.rename_file')
def test_rename_file_updates_cached_extension_and_respects_siblings(mock_rename, temp_db_path, tmp_path):
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(temp_db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        item = _make_item(id='f1', name='paper', mimeType='application/octet-stream', md5Checksum=MD5_A)
        cache.upsert_item(item)
        old_path = _seed_cached_file(cache, item, b'pdf-bytes')

        cache.rename_file('f1', 'paper.pdf')
        mock_rename.assert_called_once_with('f1', 'paper.pdf')
        new_path = cache.get_cache_path_for_file(cache.get_item('f1'))
        assert not old_path.exists()
        assert new_path is not None and new_path.is_file()
        assert new_path.read_bytes() == b'pdf-bytes'

        # With a sibling sharing MD5_A, renaming f1 must leave the sibling's cached file intact.
        sibling = _make_item(id='f2', name='copy.pdf', mimeType='application/pdf', md5Checksum=MD5_A)
        cache.upsert_item(sibling)
        cache.rename_file('f1', 'paper.bin')
        assert new_path.is_file()
