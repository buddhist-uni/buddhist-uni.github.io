from collections import OrderedDict
import hashlib
import importlib.util
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
import yaml

import local_gdrive


def _md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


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
        'md5Checksum': 'a' * 32,
    }
    base.update(overrides)
    return base


def _write_bucket_file(cache_dir: Path, hashval: str, ext: str, content: bytes = b'data') -> Path:
    path = cache_dir / hashval[:2] / f"{hashval[2:]}{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.fixture(scope="module")
def gdrive_cache():
    try:
        import gdrive_cache as mod
        return mod
    except RuntimeError:
        spec = importlib.util.spec_from_file_location(
            "_gdrive_cache_isolated",
            Path(__file__).with_name("gdrive_cache.py"),
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        fake_gdrive = types.SimpleNamespace(gcache=None)
        fake_bulk_import = types.SimpleNamespace(BULK_PDF_FOLDER_NAMES={}, BulkPDFType=object)
        fake_website = types.SimpleNamespace()
        with mock.patch.dict(sys.modules, {
            'gdrive': fake_gdrive,
            'bulk_import': fake_bulk_import,
            'website': fake_website,
        }):
            spec.loader.exec_module(mod)
        return mod


@pytest.fixture
def temp_cache(tmp_path):
    db_path = tmp_path / 'drive.sqlite'
    cache_dir = tmp_path / 'file_cache'
    cache_dir.mkdir()
    with local_gdrive.DriveCache(db_path) as cache:
        cache.set_file_cache_dir(cache_dir)
        yield cache


def test_live_files_and_safety_boundaries_preserved(gdrive_cache, temp_cache, capsys):
    cache_dir = temp_cache.file_cache_dir
    md5_pdf = _md5_hex(b'pdf-bytes')
    md5_shared = _md5_hex(b'shared-bytes')

    pdf = _make_item(id='f1', name='paper.pdf', md5Checksum=md5_pdf)
    sib1 = _make_item(id='f2', name='img.jpg', mimeType='image/jpeg', md5Checksum=md5_shared)
    sib2 = _make_item(id='f3', name='img.jpeg', mimeType='image/jpeg', md5Checksum=md5_shared)
    gdoc = _make_item(
        id='gdoc1', version=3, name='Notes',
        mimeType='application/vnd.google-apps.document', md5Checksum=None,
    )
    gsheet = _make_item(
        id='gsheet1', version=2, name='Sheet',
        mimeType='application/vnd.google-apps.spreadsheet', md5Checksum=None,
    )
    folder = _make_item(
        id='folder1', name='Folder',
        mimeType='application/vnd.google-apps.folder', md5Checksum=None,
    )
    shortcut = _make_item(
        id='sc1', name='Link',
        mimeType='application/vnd.google-apps.shortcut',
        md5Checksum=None,
        shortcutDetails={'targetId': 'f1', 'targetMimeType': 'application/pdf'},
    )
    for item in (pdf, sib1, sib2, gdoc, gsheet, folder, shortcut):
        temp_cache.upsert_item(item)

    live_files = []
    for item in (pdf, sib1, sib2, gdoc, gsheet):
        p = temp_cache.get_cache_path_for_file(item)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'live-content')
        live_files.append(p)

    # Untouched non-bucket entries: trash/, dotfiles, and arbitrary root dirs/files.
    trash_file = cache_dir / 'trash' / '2025' / '01' / 'old.pdf'
    trash_file.parent.mkdir(parents=True, exist_ok=True)
    trash_file.write_bytes(b'trashed')
    dot_file = cache_dir / '.stfolder' / 'marker'
    dot_file.parent.mkdir(parents=True, exist_ok=True)
    dot_file.write_bytes(b'syncthing')
    root_note = cache_dir / 'README.txt'
    root_note.write_text('keep me')

    to_rename, to_trash, to_delete, delete_bytes, trash_bytes, live_bytes = gdrive_cache.scan_cache_for_cleanup(temp_cache)

    assert to_rename == []
    assert to_trash == []
    assert to_delete == []
    assert delete_bytes == 0
    assert trash_bytes == 0
    assert live_bytes == len(live_files) * len(b'live-content')
    assert trash_file.exists()
    assert dot_file.exists()
    assert root_note.exists()

    # Even with nothing dangling and nothing moved to trash, clean reminds about trash/ size.
    gdrive_cache.clean_dangling_files(cache=temp_cache)
    out = capsys.readouterr().out
    assert "No dangling files found" in out
    assert f"{cache_dir / 'trash'} currently uses" in out


def test_extension_mismatch_rename_and_redundant_copy_delete(gdrive_cache, temp_cache):
    cache_dir = temp_cache.file_cache_dir
    md5_rename = _md5_hex(b'rename-me')
    md5_already = _md5_hex(b'already-there')

    item1 = _make_item(id='f1', name='photo.jpg', mimeType='image/jpeg', md5Checksum=md5_rename)
    item2 = _make_item(id='f2', name='scan.pdf', mimeType='application/pdf', md5Checksum=md5_already)
    temp_cache.upsert_item(item1)
    temp_cache.upsert_item(item2)

    # Old extension for item1 (new .jpg does not exist yet) + second extra copy (.png).
    old_ext1 = _write_bucket_file(cache_dir, md5_rename, '.jpeg', b'rename-me')
    extra_ext1 = _write_bucket_file(cache_dir, md5_rename, '.png', b'rename-me')

    # Live .pdf already exists for item2, plus leftover .bin copy.
    live_pdf = _write_bucket_file(cache_dir, md5_already, '.pdf', b'already-there')
    leftover_bin = _write_bucket_file(cache_dir, md5_already, '.bin', b'already-there')

    to_rename, to_trash, to_delete, _, _, _ = gdrive_cache.scan_cache_for_cleanup(temp_cache)

    expected_target = temp_cache.get_cache_path_for_file(item1)
    assert len(to_rename) == 1
    assert to_rename[0][1] == expected_target
    assert to_rename[0][0] in (old_ext1, extra_ext1)
    assert to_trash == []
    # The unclaimed second mismatched copy and item2's leftover .bin are marked for deletion.
    other_ext1 = extra_ext1 if to_rename[0][0] == old_ext1 else old_ext1
    assert set(to_delete) == {other_ext1, leftover_bin}

    gdrive_cache.clean_dangling_files(yes=True, cache=temp_cache)
    assert expected_target.is_file()
    assert expected_target.read_bytes() == b'rename-me'
    assert not other_ext1.exists()
    assert live_pdf.is_file()
    assert not leftover_bin.exists()


def test_trash_relocation_and_collisions(gdrive_cache, temp_cache):
    cache_dir = temp_cache.file_cache_dir
    b1 = b'trashed-one'
    b2 = b'trashed-two'
    b3 = b'already-in-trash'
    b4 = b'collides-with-existing'
    m1, m2, m3, m4 = _md5_hex(b1), _md5_hex(b2), _md5_hex(b3), _md5_hex(b4)

    # Seed trashed items directly into trashed_drive_items without moving cache files first.
    t1 = _make_item(id='t1', name='same.pdf', modifiedTime='2026-04-10T00:00:00Z', trashed=True, md5Checksum=m1)
    t2 = _make_item(id='t2', name='same.pdf', modifiedTime='2026-04-12T00:00:00Z', trashed=True, md5Checksum=m2)
    t3 = _make_item(id='t3', name='dup.pdf', modifiedTime='2026-05-01T00:00:00Z', trashed=True, md5Checksum=m3)
    t4 = _make_item(id='t4', name='conflict.pdf', modifiedTime='2026-05-02T00:00:00Z', trashed=True, md5Checksum=m4)
    tgdoc = _make_item(
        id='tgdoc', version=7, name='OldDoc',
        mimeType='application/vnd.google-apps.document',
        modifiedTime='2026-06-03T00:00:00Z', trashed=True, md5Checksum=None,
    )
    for item in (t1, t2, t3, t4, tgdoc):
        temp_cache.upsert_item(item)

    p1 = _write_bucket_file(cache_dir, m1, '.pdf', b1)
    p1_dup_ext = _write_bucket_file(cache_dir, m1, '.PDF', b1)
    p2 = _write_bucket_file(cache_dir, m2, '.pdf', b2)
    p3 = _write_bucket_file(cache_dir, m3, '.pdf', b3)
    p4 = _write_bucket_file(cache_dir, m4, '.pdf', b4)
    gdoc_hash = _md5_hex(b'tgdoc7')
    pgdoc = _write_bucket_file(cache_dir, gdoc_hash, '.docx', b'gdoc-v7-bytes')

    # Pre-seed trash for t3 (identical bytes) and t4 (different bytes).
    t3_trash = cache_dir / 'trash' / '2026' / '05' / 'dup.pdf'
    t3_trash.parent.mkdir(parents=True, exist_ok=True)
    t3_trash.write_bytes(b3)

    t4_trash = cache_dir / 'trash' / '2026' / '05' / 'conflict.pdf'
    t4_trash.write_bytes(b'other-trashed-file')

    gdrive_cache.clean_dangling_files(yes=True, cache=temp_cache)

    # t1 and t2 shared 'same.pdf' in 2026/04: one gets same.pdf, the other is disambiguated.
    april_files = sorted((cache_dir / 'trash' / '2026' / '04').iterdir())
    assert len(april_files) == 2
    assert {f.read_bytes() for f in april_files} == {b1, b2}
    assert not p1.exists() and not p1_dup_ext.exists() and not p2.exists()

    # t3 already existed with identical content: bucket copy deleted, trash intact.
    assert not p3.exists()
    assert t3_trash.read_bytes() == b3

    # t4 collided with different content: original kept and t4 disambiguated.
    assert not p4.exists()
    assert t4_trash.read_bytes() == b'other-trashed-file'
    disambiguated_t4 = cache_dir / 'trash' / '2026' / '05' / f"conflict_{m4[:8]}.pdf"
    assert disambiguated_t4.is_file()
    assert disambiguated_t4.read_bytes() == b4

    # Trashed GDoc moved to trash/2026/06/OldDoc.
    assert not pgdoc.exists()
    trashed_gdoc = cache_dir / 'trash' / '2026' / '06' / 'OldDoc'
    assert trashed_gdoc.is_file()
    assert trashed_gdoc.read_bytes() == b'gdoc-v7-bytes'


def test_dangling_unreferenced_stale_versions_and_part_files_deleted(gdrive_cache, temp_cache):
    cache_dir = temp_cache.file_cache_dir
    live_md5 = _md5_hex(b'live-no-ext')
    live_no_ext = _make_item(id='f1', name='README', mimeType='application/octet-stream', md5Checksum=live_md5)
    gdoc = _make_item(
        id='gd1', version=5, name='Essay',
        mimeType='application/vnd.google-apps.document', md5Checksum=None,
    )
    temp_cache.upsert_item(live_no_ext)
    temp_cache.upsert_item(gdoc)

    # Interrupted .part download for an extensionless live file MUST be deleted, NOT renamed!
    part_no_ext = _write_bucket_file(cache_dir, live_md5, '.part', b'partial')
    part_with_ext = _write_bucket_file(cache_dir, _md5_hex(b'other'), '.pdf.part', b'partial-pdf')
    stale_gdoc = _write_bucket_file(cache_dir, _md5_hex(b'gd14'), '.docx', b'old-v4')
    orphan = _write_bucket_file(cache_dir, _md5_hex(b'orphan'), '.epub', b'orphan-bytes')

    to_rename, to_trash, to_delete, _, _, _ = gdrive_cache.scan_cache_for_cleanup(temp_cache)

    assert to_rename == []
    assert to_trash == []
    assert set(to_delete) == {part_no_ext, part_with_ext, stale_gdoc, orphan}


def test_dry_run_and_yes_print_every_file_to_remove(gdrive_cache, temp_cache, capsys):
    cache_dir = temp_cache.file_cache_dir
    orphans = [
        _write_bucket_file(cache_dir, _md5_hex(f'orphan-{i}'.encode()), '.pdf', b'x' * (i + 1))
        for i in range(20)
    ]

    with mock.patch.object(gdrive_cache, 'prompt') as mock_prompt:
        gdrive_cache.clean_dangling_files(dry_run=True, cache=temp_cache)
        mock_prompt.assert_not_called()

    out = capsys.readouterr().out
    for p in orphans:
        assert str(p.relative_to(cache_dir)) in out
        assert p.exists()
    assert "Dry run: no files were modified or deleted." in out
    assert "backup --delete-beyond" in out

    with mock.patch.object(gdrive_cache, 'prompt') as mock_prompt:
        gdrive_cache.clean_dangling_files(yes=True, cache=temp_cache)
        mock_prompt.assert_not_called()

    out = capsys.readouterr().out
    for p in orphans:
        assert str(p.relative_to(cache_dir)) in out
        assert not p.exists()
    assert "backup --delete-beyond" in out


def test_interactive_mode_sampling_only_for_unlinks_and_respects_cancel(gdrive_cache, temp_cache, capsys):
    cache_dir = temp_cache.file_cache_dir
    m_trash = _md5_hex(b'trashed-item')
    temp_cache.upsert_item(_make_item(id='t1', name='gone.pdf', trashed=True, md5Checksum=m_trash))
    p_trash = _write_bucket_file(cache_dir, m_trash, '.pdf', b'trashed-item')
    orphans = [
        _write_bucket_file(cache_dir, _md5_hex(f'item-{i}'.encode()), '.txt', b'abc')
        for i in range(20)
    ]

    # Prompts in order:
    # 1. Move 1 file to trash? -> True (no sampling prompt!)
    # 2. See random selection of unlinks? -> True
    # 3. See random selection of unlinks again? -> False
    # 4. Continue to delete 20 files? -> False (cancel)
    with mock.patch.object(gdrive_cache, 'prompt', side_effect=[True, True, False, False]) as mock_prompt:
        gdrive_cache.clean_dangling_files(cache=temp_cache)

    assert mock_prompt.call_count == 4
    assert "Move these 1 files to trash?" in mock_prompt.call_args_list[0].args[0]
    assert "random selection" in mock_prompt.call_args_list[1].args[0]
    assert "continue to delete" in mock_prompt.call_args_list[3].args[0]
    assert not p_trash.exists()
    assert (cache_dir / 'trash' / '2026' / '03' / 'gone.pdf').is_file()
    assert all(p.exists() for p in orphans)
    out = capsys.readouterr().out
    assert "Okay. Will skip then!" in out
    assert f"{cache_dir / 'trash'} currently uses" in out
    assert "backup --delete-beyond" in out


def test_clear_cache_beyond_level_reminds_about_clean(gdrive_cache, temp_cache, capsys):
    with mock.patch.object(gdrive_cache.gdrive, 'gcache', temp_cache):
        with mock.patch.object(gdrive_cache, 'BACKUP_LEVELS', {}):
            gdrive_cache.clear_cache_beyond_level(delete_beyond=10)
    out = capsys.readouterr().out
    assert "gdrive_cache.py clean" in out


def test_shared_thumbnails_kept_for_live_items_and_pruned_for_dangling(gdrive_cache, temp_cache):
    from strutils import thumbnail_path_for_file

    cache_dir = temp_cache.file_cache_dir
    live_cached = _make_item(id='f1', name='cached.pdf', md5Checksum=_md5_hex(b'cached-pdf'))
    live_uncached = _make_item(id='f2', name='preview_only.pdf', md5Checksum=_md5_hex(b'preview-only'))
    temp_cache.upsert_item(live_cached)
    temp_cache.upsert_item(live_uncached)

    cached_path = temp_cache.get_cache_path_for_file(live_cached)
    cached_path.parent.mkdir(parents=True, exist_ok=True)
    cached_path.write_bytes(b'cached-pdf')
    uncached_path = temp_cache.get_cache_path_for_file(live_uncached)

    # 1. Thumbnail for a live cached file (strutils file:// URI hash).
    t_cached = thumbnail_path_for_file(cached_path, shared=True, size='normal')
    t_cached.parent.mkdir(parents=True, exist_ok=True)
    t_cached.write_bytes(b'png-cached')

    # 2. Thumbnail for a live uncached file (e.g. gdrive_app preview).
    t_uncached = thumbnail_path_for_file(uncached_path, shared=True, size='large')
    t_uncached.parent.mkdir(parents=True, exist_ok=True)
    t_uncached.write_bytes(b'png-uncached')

    # 3. Freedesktop shared-spec thumbnail (basename hash) for live cached file.
    t_spec = cached_path.parent / '.sh_thumbnails' / 'normal' / f"{_md5_hex(cached_path.name.encode())}.png"
    t_spec.write_bytes(b'png-spec')

    # 4. Orphaned thumbnail for a file no longer in drive_items.
    orphan_path = cache_dir / cached_path.parent.name / f"{'f' * 30}.pdf"
    t_orphan = thumbnail_path_for_file(orphan_path, shared=True, size='normal')
    t_orphan.write_bytes(b'png-orphan')

    to_rename, to_trash, to_delete, _, _, _ = gdrive_cache.scan_cache_for_cleanup(temp_cache)

    assert to_rename == []
    assert to_trash == []
    assert to_delete == [t_orphan]

    gdrive_cache.clean_dangling_files(yes=True, cache=temp_cache)
    assert t_cached.is_file()
    assert t_uncached.is_file()
    assert t_spec.is_file()
    assert not t_orphan.exists()


def _build_test_levels(gdrive_cache, temp_cache):
    m_shared = _md5_hex(b'shared-bytes')
    m_small = _md5_hex(b'small-file')
    m_big = _md5_hex(b'x' * 500)
    m_uncached = _md5_hex(b'not-on-disk')

    shared = _make_item(id='f_shared', name='shared.pdf', parents=['dir_pub'], size=12, md5Checksum=m_shared)
    small = _make_item(id='f_small', name='small.pdf', parents=['dir_unread'], size=10, md5Checksum=m_small)
    big = _make_item(id='f_big', name='big: title.pdf', parents=['dir_priv'], size=500, md5Checksum=m_big)
    uncached = _make_item(id='f_uncached', name='uncached.pdf', parents=['dir_priv'], size=999, md5Checksum=m_uncached)
    gdoc = _make_item(
        id='gdoc1', version=2, name='Notes', parents=['dir_priv'], size=0,
        mimeType='application/vnd.google-apps.document', md5Checksum=None,
    )
    for item in (shared, small, big, uncached, gdoc):
        temp_cache.upsert_item(item)

    paths = {}
    for item, payload in ((shared, b'shared-bytes'), (small, b'small-file'), (big, b'x' * 500), (gdoc, b'g' * 200)):
        p = temp_cache.get_cache_path_for_file(item)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
        paths[item['id']] = p

    later_called = []

    def later_finder():
        later_called.append(True)
        return []

    levels = OrderedDict([
        (1, gdrive_cache.BackupLevel(1, 'first', 'first level', lambda: [shared])),
        (10, gdrive_cache.BackupLevel(10, 'High', 'breakpoint')),
        (15, gdrive_cache.BackupLevel(15, 'second', 'second level', lambda: [shared, small, big, uncached, gdoc])),
        (30, gdrive_cache.BackupLevel(30, 'later', 'later level', later_finder)),
    ])
    folder_names = {
        'dir_pub': 'ethics',
        'dir_priv': 'ethics/Private',
        'dir_unread': 'ethics/Unread',
    }
    return levels, paths, folder_names, later_called


def test_list_level_files_excludes_earlier_levels_persists_yaml_and_opens_editor(gdrive_cache, temp_cache, capsys, monkeypatch):
    levels, paths, folder_names, later_called = _build_test_levels(gdrive_cache, temp_cache)
    monkeypatch.setenv('EDITOR', 'myvim -R')
    opened_cmds = []

    try:
        with (
            mock.patch.object(gdrive_cache.gdrive, 'folderid_to_course_string', side_effect=lambda fid: folder_names[fid], create=True),
            mock.patch.object(gdrive_cache.subprocess, 'run', side_effect=lambda cmd: opened_cmds.append(cmd)),
        ):
            gdrive_cache.list_level_files(15, cache=temp_cache, backup_levels=levels)

        assert later_called == []
        assert len(opened_cmds) == 1
        assert opened_cmds[0][:2] == ['myvim', '-R']
        tmp_path = Path(opened_cmds[0][2])
        assert tmp_path.is_file()
        assert str(tmp_path) in capsys.readouterr().out
        text = tmp_path.read_text()
        assert text.startswith("# Level 15 (second) — 3 cached files unique to this level")
        assert yaml.safe_load(text) == [
            {
                'folder': 'ethics/Private',
                'name': 'big: title.pdf',
                'size': '500b',
                'bytes': 500,
                'path': str(paths['f_big']),
            },
            {
                'folder': 'ethics/Private',
                'name': 'Notes',
                'size': '200b',
                'bytes': 200,
                'path': str(paths['gdoc1']),
            },
            {
                'folder': 'ethics/Unread',
                'name': 'small.pdf',
                'size': '10b',
                'bytes': 10,
                'path': str(paths['f_small']),
            },
        ]
    finally:
        for cmd in opened_cmds:
            Path(cmd[-1]).unlink(missing_ok=True)


def test_levels_stats_interactive_loop(gdrive_cache, temp_cache, capsys, monkeypatch):
    levels, paths, folder_names, _ = _build_test_levels(gdrive_cache, temp_cache)
    monkeypatch.setenv('EDITOR', 'vim')
    opened_cmds = []

    try:
        with (
            mock.patch.object(gdrive_cache.gdrive, 'folderid_to_course_string', side_effect=lambda fid: folder_names[fid], create=True),
            mock.patch('builtins.input', side_effect=['10', '999', '15', '']),
            mock.patch.object(gdrive_cache.subprocess, 'run', side_effect=lambda cmd: opened_cmds.append(cmd)),
        ):
            gdrive_cache.print_backup_levels_list(statistics=True, cache=temp_cache, backup_levels=levels)

        out = capsys.readouterr().out
        assert "is a breakpoint" in out
        assert "Invalid level '999'" in out
        assert len(opened_cmds) == 1
        tmp_path = Path(opened_cmds[0][1])
        assert tmp_path.is_file()
        assert str(tmp_path) in out
        parsed = yaml.safe_load(tmp_path.read_text())
        assert [e['path'] for e in parsed] == [str(paths['f_big']), str(paths['gdoc1']), str(paths['f_small'])]
    finally:
        for cmd in opened_cmds:
            Path(cmd[-1]).unlink(missing_ok=True)
