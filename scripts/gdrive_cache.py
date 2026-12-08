#!/bin/python3

import gdrive
from enum import StrEnum
from collections.abc import Collection
from collections import OrderedDict, deque
import random
from mimetypes import guess_extension
from pathlib import Path
from typing import Callable, Optional
from tqdm import tqdm
import os
import shlex
import subprocess
import sys
import tempfile
import shutil
import yaml
from strutils import (
  md5,
  prompt,
  format_size,
)
from executils import (
  graceful_threadmap,
  ThreadSafeSet,
  DelayedKeyboardInterrupt,
)
from yaspin import yaspin
import googleapiclient.errors as gerrors
from bulk_import import BULK_PDF_FOLDER_NAMES, BulkPDFType
import website

# We'll stop downloading when we have only this much space left
MIN_FREE_SPACE = 2**34 # 16 GB

def query_cache(sql: str, variables: tuple=tuple()) -> list[dict]:
  """Performs a query, filtering out shortcuts and shuffling the results"""
  ret = gdrive.gcache.sql_query(
    "shortcut_target IS NULL AND " + sql,
    variables,
  )
  random.shuffle(ret)
  return ret

def query_my_cache(sql: str='', variables: tuple=tuple()) -> list[dict]:
  return query_cache(
    "owner = 1" + (f" AND {sql}" if sql else ''),
    variables,
  )

def query_parent_name(parent_name: str) -> list[dict]:
  ret = gdrive.gcache.parent_sql_query(
    "parent.name = ?",
    (parent_name,)
  )
  random.shuffle(ret)
  return ret

class BackupLevel:
  def __init__(self, level: int, name: str, description: str, finder: Optional[Callable[[], list[dict]]] = None):
    self.level = level
    self.name = name
    self.description = description
    self.finder = finder

  def find_files(self) -> list[dict]:
    """Finds and yields/returns the files to be backed up at this level."""
    if self.finder:
      return self.finder()
    return []

BACKUP_LEVELS: OrderedDict[int, BackupLevel] = OrderedDict()

def add_backup_level(level: int, name: str, description: str, finder: Optional[Callable[[], list[dict]]] = None):
  global BACKUP_LEVELS
  BACKUP_LEVELS[level] = BackupLevel(level, name, description, finder)
  BACKUP_LEVELS = OrderedDict(sorted(BACKUP_LEVELS.items()))

def backup_level(level: int, name: str, description: str):
  """Decorator to register a function as a backup level finder."""
  def decorator(func: Callable[[], list[dict]]):
    add_backup_level(level, name, description, func)
    return func
  return decorator

add_backup_level(0,  "Cache Only", "Don't proactively fill the cache at all")

class TagFolderTypes(StrEnum):
  PUBLIC = 'public'
  PRIVATE = 'private'
  NONTAG_PUBLIC_SUBS = 'public/*'
  UNREAD = 'private/unread'
  ARCHIVE = 'private/archive'

def get_folders_of_types_for_tag(
  tag_slug: str,
  include_folders: None | Collection[TagFolderTypes]=None,
) -> list[dict]:
  folder_json = gdrive.FOLDERS_DATA()
  if tag_slug not in folder_json:
    return []
  if not include_folders:
    include_folders = {
      TagFolderTypes.PUBLIC,
      TagFolderTypes.NONTAG_PUBLIC_SUBS,
      TagFolderTypes.PRIVATE,
    }
  private_link = folder_json[tag_slug]['private']
  public_link = folder_json[tag_slug]['public']
  public_id = gdrive.folderlink_to_id(public_link) if public_link else None
  private_id = gdrive.folderlink_to_id(private_link) if private_link else None
  ret = []
  if private_id:
    private_subfolders = gdrive.gcache.get_subfolders(
      parent_id=private_id,
      include_shortcuts=False,
    )
  else:
    private_subfolders = []
  for inc_type in set(include_folders):
    match inc_type:
      case TagFolderTypes.PUBLIC:
        if public_id:
          val = gdrive.gcache.get_item(public_id)
          assert val is not None, f"drive_folders.json['{tag_slug}']['public'] has a bad value"
          ret.append(val)
      case TagFolderTypes.PRIVATE:
        if private_id:
          val = gdrive.gcache.get_item(private_id)
          assert val is not None, f"drive_folders.json['{tag_slug}']['private'] has a bad value"
          ret.append(val)
      case TagFolderTypes.NONTAG_PUBLIC_SUBS:
        if public_id:
          folderids_to_tag = gdrive.load_folder_slugs()
          public_subfolders = [public_id] # recursive
          while public_subfolders:
            subid = public_subfolders.pop()
            for sf in gdrive.gcache.get_subfolders(parent_id=subid, include_shortcuts=False):
              if sf['id'] not in folderids_to_tag:
                ret.append(sf)
                public_subfolders.append(sf['id'])
      case TagFolderTypes.UNREAD:
        for sf in private_subfolders:
          if 'unread' in sf['name'].lower():
            ret.append(sf)
      case TagFolderTypes.ARCHIVE:
        for sf in private_subfolders:
          if sf['name'].lower().startswith('archive'):
            ret.append(sf)
  return ret

def find_files_for_tag(tag_slug: str, include_av: bool=False, include_folders: Collection[TagFolderTypes] | None=None) -> list[dict]:
  folders = get_folders_of_types_for_tag(tag_slug, include_folders)
  if not folders:
    return []
  nqs = ['?'] * len(folders)
  nqs = ', '.join(nqs)
  bad_mime_prefixes = ['application/vnd.google-apps']
  if not include_av:
    bad_mime_prefixes.extend([
      'audio/',
      'video/',
      'application/zip',
    ])
  bad_mime_prefixes = [
    f"mime_type LIKE '{prefix}%'"
    for prefix in bad_mime_prefixes
  ]
  all_files = gdrive.gcache.sql_query(
    f"parent_id IN ({nqs}) AND NOT ({' OR '.join(bad_mime_prefixes)})",
    tuple(sf['id'] for sf in folders),
  )
  return all_files

def find_unlinked_tag_content(
  include_folders: set[TagFolderTypes]=set(),
  include_av=False,
) -> list[dict]:
  ret = []
  for tag in website.tags:
    all_files = find_files_for_tag(tag.slug, include_av=include_av, include_folders=include_folders)
    all_files = [
      file for file in all_files
      if file['id'] not in website.data.linked_ids
    ]
    random.shuffle(all_files)
    ret.extend(all_files)
  return ret

@backup_level(1, "lone published", "Non-av files in tags without a source")
def first_priorities() -> list[dict]:
  return find_unlinked_tag_content()

@backup_level(3, "public archive", "shared, untagged files")
def find_public_archive_files() -> list[dict]:
  ARCHIVE_FOLDER_ID = gdrive.folderlink_to_id(gdrive.FOLDERS_DATA()[""]["public"])
  return query_my_cache("parent_id = ?", (ARCHIVE_FOLDER_ID,))

@backup_level(4, "scanned books", "Books I personally scanned")
def find_book_scans() -> list[dict]:
  return gdrive.gcache.parent_sql_query(
    "parent.parent_id = '1WrMEkkL4be_hLvn43w0TFqOdzCycfyz2'",
    tuple(),
  )

@backup_level(6, "nonsite tags", "non-av files directly in tags below the site")
def find_nonwebsite_tag_files() -> list[dict]:
  FOLDERS_DATA = gdrive.FOLDERS_DATA()
  folder_slugs = set(FOLDERS_DATA.keys()) - set(gdrive.UNIMPORTANT_SLUGS) - set(tag.slug for tag in website.tags)
  ret = []
  for tag_slug in folder_slugs:
    all_files = find_files_for_tag(tag_slug)
    all_files = [
      file for file in all_files
      if file['id'] not in website.data.linked_ids
    ]
    ret.extend(all_files)
  random.shuffle(ret)
  return ret

@backup_level(8, "unread docs", "All non-av files in tag unread folders")
def find_unread_doc_files() -> list[dict]:
  return find_unlinked_tag_content(include_folders={TagFolderTypes.UNREAD})

add_backup_level(10, "High", "All valuable items in need of backing up")

@backup_level(18, "site tag avs", "all AV files in website tag folders")
def find_all_tag_content() -> list[dict]:
  ret = []
  for tag in website.tags:
    all_files = find_files_for_tag(tag.slug, include_av=True)
    random.shuffle(all_files)
    ret.extend(all_files)
  return ret

@backup_level(12, "nonsite unreads", "unread, non-av files in tags below site-level")
def find_nonwebsite_tag_files() -> list[dict]:
  FOLDERS_DATA = gdrive.FOLDERS_DATA()
  folder_slugs = set(FOLDERS_DATA.keys()) - set(gdrive.UNIMPORTANT_SLUGS) - set(tag.slug for tag in website.tags)
  ret = []
  include_folders = {
    TagFolderTypes.UNREAD,
  }
  for tag_slug in folder_slugs:
    all_files = find_files_for_tag(tag_slug, include_folders=include_folders)
    ret.extend(all_files)
  random.shuffle(ret)
  return ret

@backup_level(24, "site-unread av", "avs in unread site folders")
def find_all_private_subsitetag_content() -> list[dict]:
  include_folders={
    TagFolderTypes.UNREAD,    
  }
  ret = []
  for tag in website.tags:
    all_files = find_files_for_tag(tag.slug, include_av=True, include_folders=include_folders)
    random.shuffle(all_files)
    ret.extend(all_files)
  return ret

add_backup_level(30, "Medium", "All items in active need of backing up")

@backup_level(33, 'to go throughs', "openaccess content I've marked as next up to consider")
def find_to_go_through_files() -> list[dict]:
  ret = query_my_cache("parent_id = ?", ('1PXmhvbReaRdcuMdSTuiHuWqoxx-CqRa2',))
  ret.extend(query_parent_name(BULK_PDF_FOLDER_NAMES[BulkPDFType.TO_GO_THROUGH]))
  return ret

@backup_level(36, "all tag", "Catches all files in any tag-related folder")
def find_nonwebsite_tag_files() -> list[dict]:
  FOLDERS_DATA = gdrive.FOLDERS_DATA()
  folder_slugs = set(FOLDERS_DATA.keys()) - set(gdrive.UNIMPORTANT_SLUGS)
  ret = []
  include_folders = {t.value for t in TagFolderTypes} # get everything
  for tag_slug in folder_slugs:
    all_files = find_files_for_tag(tag_slug, include_av=True, include_folders=include_folders)
    ret.extend(all_files)
  random.shuffle(ret)
  return ret

@backup_level(57, "academia.edu", "unsorted PDFs from Academia.edu")
def find_academia_edu_pdfs() -> list[dict]:
  return query_parent_name(BULK_PDF_FOLDER_NAMES[BulkPDFType.ACADEMIA_EDU])

add_backup_level(60, "Low", "All valuable items, even backed up elsewhere")

@backup_level(66, 'core api', "The PDFs pulled from CORE yet unsorted")
def find_unsorted_core_pdfs() -> list[dict]:
  return query_parent_name(BULK_PDF_FOLDER_NAMES[BulkPDFType.CORE_API])

@backup_level(72, 'rejects', "actively rejected from the library")
def find_rejected_files() -> list[dict]:
  return query_my_cache("parent_id = ?", (gdrive.REJECTS_FOLDER_ID,))

@backup_level(78, "all obu files", "every descendant of the library roots")
def find_all_obu_files(filter_fn: Callable[[dict], bool]=None) -> list[dict]:
  ret = []
  folders_data = gdrive.FOLDERS_DATA()
  folders = deque([
    gdrive.folderlink_to_id(folders_data['root']['public']),
    gdrive.folderlink_to_id(folders_data['root']['private']),
  ])
  seen_folders = set()
  seen_files = set()
  while folders:
    folder_id = folders.popleft()
    if not folder_id or folder_id in seen_folders:
      continue
    seen_folders.add(folder_id)
    this_ret = []
    children = gdrive.gcache.get_children(folder_id)
    for child in children:
      if child['mimeType'] == 'application/vnd.google-apps.folder':
        if child['name'] not in BULK_PDF_FOLDER_NAMES.values():
          folders.append(child['id'])
        continue
      if child.get('shortcutDetails'):
        if child['shortcutDetails']['targetId'] in seen_files:
          continue
        child = gdrive.gcache.get_item(child['shortcutDetails']['targetId'])
        if not child:
          continue
      else:
        if child['id'] in seen_files:
          continue
      seen_files.add(child['id'])
      if not filter_fn or filter_fn(child):
        this_ret.append(child)
    random.shuffle(this_ret)
    ret.extend(this_ret)
  return ret

@backup_level(15, "obu pdfs", "All PDFs in the OBU hierarchy")
def find_all_obu_pdfs() -> list[dict]:
  return find_all_obu_files(lambda f: f['mimeType'] == 'application/pdf')

@backup_level(9, "one offs", "A few docs not elsewhere covered")
def list_one_off_docs() -> list[dict]:
  ret = [
    gdrive.gcache.get_item(fid) for fid in [
      '1TN6KzqD7-dEwcEJ9cs9qykuUHT_QRMpm7TVD8cT_biU',
      '1NNlHLr928Mb-NRiJKjZxdwTrsYY7cSZdR_3KulvjiYA',
      '1Yi6evYG0NsdYzVBO7o8XrCIHo3dApJ4DmlXraerzZFw',
    ]
  ]
  return [r for r in ret if r]

@backup_level(45, "obu docs", "All epubs and other text document types")
def find_all_obu_text_docs() -> list[dict]:
  DOC_EXTS = {
    'epub',
    'docx',
    'doc',
    'txt',
    'odt',
    'mobi',
    'xlsx',
    'azw',
    'azw3',
    'kfx',
    'rtf',
    'fb2',
    'djvu',
    'cbz',
    'html',
    'csv',
    'tsv',
    'md',
  }
  return find_all_obu_files(lambda f: f['name'].split('.')[-1].lower() in DOC_EXTS)

@backup_level(51, "obu audio", "All audio files in the OBU library")
def find_all_obu_audio_files() -> list[dict]:
  return find_all_obu_files(lambda f: f['mimeType'].startswith('audio'))

@backup_level(59, "obu video", "All video files in the OBU library")
def find_all_obu_audio_files() -> list[dict]:
  return find_all_obu_files(lambda f: f['mimeType'].startswith('video'))

@backup_level(84, "google docs", "My manually created Docs and Sheets")
def find_manual_docs() -> list[dict]:
  with gdrive.gcache._lock:
    ret = gdrive.gcache.cursor.execute(
      """
      SELECT file.*
      FROM drive_items file
      LEFT JOIN item_properties prop
      ON prop.file_id = file.id
        AND prop.key = 'url'
      WHERE prop.file_id IS NULL
        AND file.shortcut_target IS NULL
        AND file.owner = 1
        AND file.mime_type IN (?, ?);
      """,
      ('application/vnd.google-apps.spreadsheet', 'application/vnd.google-apps.document')
    ).fetchall()
  ret = [gdrive.gcache.row_dict_to_api_dict(dict(row)) for row in ret]
  random.shuffle(ret)
  return ret

@backup_level(90, "youtube", "JSON Files pulled from the YouTube API")
def find_youtube_metadata() -> list[dict]:
  return query_my_cache("parent_id = ?", (gdrive.YOUTUBE_METADATA_FOLDER_ID,))

add_backup_level(100, "Comprehensive", "All reasonable items")

@backup_level(106, 'old versions', 'slated for eventual deletion anyway')
def find_old_versions() ->  list[dict]:
  return query_my_cache("parent_id = ?", (gdrive.OLD_VERSIONS_FOLDER_ID,))

@backup_level(112, "google docs", "All GDocs, including the autogenerated ones")
def find_all_gdocs() -> list[dict]:
  return query_my_cache("mime_type = ?", ('application/vnd.google-apps.document',))

@backup_level(118, "pkl files", "All files ending in .pkl (e.g. NORMALIZED_TEXT_FOLDER)")
def find_all_pkl_files() -> list[dict]:
  return query_my_cache("name LIKE '%.pkl'")

@backup_level(126, "All Owned", "Literally every file I own")
def find_all_my_files() -> list[dict]:
  return query_my_cache("")

@backup_level(127, "All Accessible", "Also backs up files shared with OBU")
def find_all_shared_files() -> list[dict]:
  return query_cache("owner > 1")

SEEN_IDS = ThreadSafeSet() # Make sure we only `download_file_to_cache` at most once per run
def download_file_to_cache(file: dict, verbose=False) -> str | None:
    """Will try its best, following shortcuts, exporting docs, etc."""
    if file['id'] in SEEN_IDS:
      return None
    _, _, freespace = shutil.disk_usage(gdrive.gcache.file_cache_dir)
    if freespace < file['size'] + MIN_FREE_SPACE:
      raise OSError(f"We've filled up the disk as much as I'm comfortable with")
    SEEN_IDS.add(file['id'])
    return gdrive.gcache.download_file_to_cache(file)

def run_backup_level(level: BackupLevel, parallelism=14):
  print(f"Starting backup level {level.level} ({level.name})...")
  with yaspin(text="Identifying files..."):
    files = level.find_files()
  graceful_threadmap(download_file_to_cache, files, unit='f', max_workers=parallelism)
  print(f"Done backing up to level {level.level}!")

def sideload_file(file: Path, cache_dir: Path, parent_folder: str | None, move: bool, check: bool):
  """moves (or copies, if not `move`) `file` into `cache_dir`
  
  If the file doesn't exist in `gdrive.gcache` then it's uploaded to `parent_folder` (else skipped)"""
  assert cache_dir.is_dir()
  hashval = md5(file)
  target_path = gdrive.gcache.get_cache_path_for_md5(hashval)
  if not target_path:
    if not parent_folder:
      print(f"WARNING: Skipping untracked file {file}")
      return
    newid = gdrive.gcache.upload_file(file, folder_id=parent_folder)
    target_path = gdrive.gcache.get_cache_path_for_md5(hashval)
    assert target_path is not None
  assert target_path.suffix == file.suffix.lower(), f"How did we get a different extension {target_path.suffix} for {file}?"
  is_in_trash = target_path.parent.parent.parent.name == 'trash'
  if is_in_trash:
    if target_path.exists() and md5(target_path) != hashval:
      new_path = target_path.with_stem(file.stem)
      if new_path.exists() and md5(new_path) != hashval:
        raise FileExistsError(f"{new_path} also exists with a different file. Idk what to do now")
      target_path = new_path
    print(f"WARNING: File was trashed. Placing in {target_path}")
  if target_path.exists():
    if not check or md5(target_path) == hashval:
      if move:
        file.unlink()
      return
    print(f"Found corrupted: {target_path}")
    target_path.unlink()
  target_path.parent.mkdir(exist_ok=True, parents=is_in_trash)
  with DelayedKeyboardInterrupt():
    if move:
      shutil.move(src=file, dst=target_path)
    else:
      shutil.copy2(file, target_path)


def sideload_main(
  files: Collection[Path],
  parent_folder: str | None = None,
  move: bool = True,
  recurse: bool = False,
  check: bool = False,
):
  if parent_folder:
    if parent_folder.startswith(gdrive.FOLDER_LINK_PREFIX):
      parent_folder = gdrive.folderlink_to_id(parent_folder)
    folder = gdrive.gcache.get_item(parent_folder)
    if not folder:
      raise ValueError(f"Folder with ID {parent_folder} not found")
    if folder['mimeType'] != 'application/vnd.google-apps.folder':
      raise ValueError(f"{parent_folder} is not a Google Drive Folder, but a {folder['mimeType']}")
  to_remove = set()
  for file in files:
    if not file.exists():
      raise FileNotFoundError(file)
    if file.is_dir():
      if not recurse:
        raise ValueError(f"{file} is a directory! Please specify files or use -r")
      to_remove.add(file)
      for child in file.iterdir():
        files.append(child)
  files = [f for f in files if f not in to_remove]
  if len(files) > 1:
    file_iter = tqdm(files)
  else:
    file_iter = iter(files)
  for file in file_iter:
    sideload_file(file, gdrive.gcache.file_cache_dir, parent_folder, move, check)

def get_saved_backup_level() -> int | None:
  with gdrive.gcache._lock:
    row = gdrive.gcache.cursor.execute(
      "SELECT value FROM metadata WHERE key = 'backup_level';"
    ).fetchone()
    if row:
      return int(row['value'])
    return None

def save_backup_level(level: int):
  with gdrive.gcache._lock:
    gdrive.gcache.cursor.execute(
      "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
      ('backup_level', str(level), )
    )
    gdrive.gcache.conn.commit()

def backup_main(from_level: int=0, new_max_level: int | None=None, parallelism: int=0, delete_beyond: int|None=None):
  import sys
  if delete_beyond:
    clear_cache_beyond_level(delete_beyond)
  if new_max_level is not None:
    save_backup_level(new_max_level)
    max_level = new_max_level
  else:
    max_level = get_saved_backup_level()
    if max_level is None:
      print("ERROR: No backup level supplied and no previous level found in the database. Please provide a --level.", file=sys.stderr)
      sys.exit(1)
  if max_level == 0:
    print('The cache is set to "cach only" mode. Nothing further to do.')
    sys.exit(0)
  print(f"Will now back up GDrive to a level {max_level}")
  for level in BACKUP_LEVELS.values():
    if not level.finder:
      continue
    if level.level < from_level:
      print(f"Skipping level {level.level} {level.name}")
      continue
    if level.level > max_level:
      break
    if parallelism < 1:
      parallelism = 14
    run_backup_level(level, parallelism=parallelism)
  print(f"All files with priority <= {max_level} are now saved locally!")

def confirm_and_delete(
  items: list,
  get_path: Callable,
  format_item: Callable,
  space_to_be_freed: int,
  space_not_to_be_freed: int,
  dry_run: bool = False,
  yes: bool = False,
):
  print(f"We've identified {len(items)} local files to delete")
  if dry_run or yes or len(items) <= 15:
    for item in items:
      print(f"  {format_item(item)}")
  else:
    while prompt("Would you like to see a random selection of the files we will delete?"):
      for item in random.sample(items, 10):
        print(f"  {format_item(item)}")
  print(f"We expect that {format_size(space_to_be_freed)} will be freed and {format_size(space_not_to_be_freed)} will still be used by the cache.")
  if dry_run:
    return
  if not yes and not prompt(f"Would you like to continue to delete these {len(items)} files?"):
    print("Okay. Will skip then!")
    return
  for item in tqdm(items, unit='f', desc="rm "):
    path = get_path(item)
    assert path
    path.unlink()
  print(f"Finished! {format_size(space_to_be_freed)} has been freed from your local cache")

HEX_CHARS = frozenset("0123456789abcdef")
EXPORTABLE_GOOGLE_MIMES = (
  'application/vnd.google-apps.document',
  'application/vnd.google-apps.spreadsheet',
)

def _active_hash_for_item(item: dict) -> str | None:
  if item['mimeType'] in EXPORTABLE_GOOGLE_MIMES:
    return md5(item['id'] + str(item['version']))
  return item.get('md5Checksum')

def _extract_cache_hash(bucket: Path, path: Path) -> str | None:
  if path.parent != bucket or path.suffix == '.part':
    return None
  prefix = path.name[:30]
  if len(prefix) == 30 and (len(path.name) == 30 or path.name[30] == '.') and set(prefix) <= HEX_CHARS:
    return bucket.name + prefix
  return None

def scan_cache_for_cleanup(cache=None) -> tuple[list[tuple[Path, Path]], list[tuple[Path, Path]], list[Path], int, int, int]:
  """Scans active hex-bucket dirs against drive_items and trashed_drive_items.

  Returns (to_rename, to_trash, to_delete, delete_bytes, trash_bytes, live_bytes).
  """
  cache = cache or gdrive.gcache
  assert isinstance(cache.file_cache_dir, Path)
  with cache._lock:
    live_rows = cache.cursor.execute(
      """
      SELECT id, version, name, mime_type AS mimeType, md5_checksum AS md5Checksum
      FROM drive_items
      WHERE shortcut_target IS NULL
        AND (md5_checksum IS NOT NULL OR mime_type IN (?, ?));
      """,
      EXPORTABLE_GOOGLE_MIMES,
    ).fetchall()
    trashed_rows = cache.cursor.execute(
      """
      SELECT id, version, name, mime_type AS mimeType, modified_time AS modifiedTime,
             trashed_time AS trashedTime, md5_checksum AS md5Checksum, 1 AS trashed
      FROM trashed_drive_items
      WHERE shortcut_target IS NULL
        AND (md5_checksum IS NOT NULL OR mime_type IN (?, ?))
      ORDER BY COALESCE(trashed_time, modified_time) DESC;
      """,
      EXPORTABLE_GOOGLE_MIMES,
    ).fetchall()

  live_paths: set[Path] = set()
  live_by_hash: dict[str, list[Path]] = {}
  live_by_bucket: dict[str, list[Path]] = {}
  for row in live_rows:
    item = dict(row)
    if (path := cache.get_cache_path_for_file(item)) is not None:
      live_paths.add(path)
      live_by_bucket.setdefault(path.relative_to(cache.file_cache_dir).parts[0], []).append(path)
      if h := _active_hash_for_item(item):
        live_by_hash.setdefault(h, []).append(path)

  trashed_by_hash: dict[str, Path] = {}
  for row in trashed_rows:
    item = dict(row)
    if (h := _active_hash_for_item(item)) and h not in trashed_by_hash:
      if (path := cache.get_cache_path_for_file(item)) is not None:
        trashed_by_hash[h] = path

  to_rename: list[tuple[Path, Path]] = []
  to_trash: list[tuple[Path, Path]] = []
  to_delete: list[Path] = []
  claimed_targets: set[Path] = set()
  claimed_trash_hashes: set[str] = set()
  delete_bytes = trash_bytes = live_bytes = 0
  resolved_cache_dir = cache.file_cache_dir.resolve()

  for bucket in cache.file_cache_dir.iterdir():
    if not (bucket.is_dir() and len(bucket.name) == 2 and set(bucket.name) <= HEX_CHARS):
      continue
    thumb_dir = bucket / '.sh_thumbnails'
    valid_thumb_stems: set[str] | None = None
    if thumb_dir.is_dir():
      valid_thumb_stems = set()
      for lp in live_by_bucket.get(bucket.name, ()):
        resolved_lp = resolved_cache_dir / lp.relative_to(cache.file_cache_dir)
        valid_thumb_stems.add(md5(f"file://{resolved_lp}"))
        valid_thumb_stems.add(md5(lp.name))
    for path in bucket.rglob('*'):
      if path.is_dir():
        continue
      size = path.lstat().st_size
      if valid_thumb_stems is not None and thumb_dir in path.parents:
        if path.suffix == '.png' and path.stem in valid_thumb_stems:
          live_bytes += size
        else:
          to_delete.append(path)
          delete_bytes += size
        continue
      if path in live_paths:
        live_bytes += size
        continue
      hashval = _extract_cache_hash(bucket, path)
      if hashval and hashval in live_by_hash:
        target = next((t for t in live_by_hash[hashval] if not t.exists() and t not in claimed_targets), None)
        if target:
          to_rename.append((path, target))
          claimed_targets.add(target)
          live_bytes += size
          continue
      elif hashval and hashval in trashed_by_hash and hashval not in claimed_trash_hashes:
        target = trashed_by_hash[hashval]
        if target.exists():
          same = target.is_file() and target.lstat().st_size == size and (md5(target) == hashval or target.read_bytes() == path.read_bytes())
          target = None if same else target.with_stem(f"{target.stem}_{hashval[:8]}")
        elif target in claimed_targets:
          target = target.with_stem(f"{target.stem}_{hashval[:8]}")
        if target and not target.exists() and target not in claimed_targets:
          to_trash.append((path, target))
          claimed_targets.add(target)
          claimed_trash_hashes.add(hashval)
          trash_bytes += size
          continue
      to_delete.append(path)
      delete_bytes += size

  return to_rename, to_trash, to_delete, delete_bytes, trash_bytes, live_bytes

def _move_cache_files(moves: list[tuple[Path, Path]], confirm_msg: str, dry_run: bool, yes: bool) -> bool:
  if dry_run or (not yes and not prompt(confirm_msg)):
    if not dry_run:
      print("Okay. Will skip then!")
    return False
  for src, dst in tqdm(moves, unit='f', desc="mv "):
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
  return True

def _print_clean_footer(cache):
  trash_dir = cache.file_cache_dir / 'trash'
  if trash_dir.is_dir():
    trash_size = sum(p.lstat().st_size for p in trash_dir.rglob('*') if not p.is_dir())
    if trash_size:
      print(f"Note: {trash_dir} currently uses {format_size(trash_size)}; empty it manually to reclaim that space.")
  print("Tip: Need to free up more space? Run 'gdrive_cache.py backup --delete-beyond <level>'.")

def clean_dangling_files(dry_run: bool = False, yes: bool = False, cache=None):
  cache = cache or gdrive.gcache
  with yaspin(text="Scanning cache for dangling files..."):
    to_rename, to_trash, to_delete, delete_bytes, trash_bytes, live_bytes = scan_cache_for_cleanup(cache)

  if not (to_rename or to_trash or to_delete):
    print(f"No dangling files found in the local cache ({format_size(live_bytes)} in use).")
    print("Nothing to do.")
    _print_clean_footer(cache)
    return

  if to_rename:
    print(f"Found {len(to_rename)} cached files with outdated extensions to rename.")
    if _move_cache_files(to_rename, f"Rename these {len(to_rename)} files to match current DB filenames?", dry_run, yes):
      print(f"Renamed {len(to_rename)} files.")

  if to_trash:
    trash_dir = cache.file_cache_dir / 'trash'
    print(f"Found {len(to_trash)} trashed files still in the active cache ({format_size(trash_bytes)}) to move to {trash_dir}.")
    if _move_cache_files(to_trash, f"Move these {len(to_trash)} files to trash?", dry_run, yes):
      print(f"Moved {len(to_trash)} files ({format_size(trash_bytes)}) to {trash_dir}.")

  if to_delete:
    confirm_and_delete(
      items=to_delete,
      get_path=lambda p: p,
      format_item=lambda p: f"{p.relative_to(cache.file_cache_dir)} ({format_size(p.lstat().st_size)})",
      space_to_be_freed=delete_bytes,
      space_not_to_be_freed=live_bytes,
      dry_run=dry_run,
      yes=yes,
    )

  if dry_run:
    print("Dry run: no files were modified or deleted.")
  _print_clean_footer(cache)

def clear_cache_beyond_level(delete_beyond: int=100):
  file_md5s_seen_already = set()
  file_md5s_seen_already.add(None)
  file_md5s_seen_already.add('')
  files_to_delete = list()
  space_to_be_freed = 0
  space_not_to_be_freed = 0
  spinner = yaspin()
  with spinner:
    for lvl, bl in BACKUP_LEVELS.items():
      if bl.finder is None:
        continue
      spinner.text = f"Analyzing files at level {lvl}"
      files = bl.finder()
      while files:
        file = files.pop()
        if file.get('md5Checksum') in file_md5s_seen_already:
          continue
        target_path = gdrive.gcache.get_cache_path_for_file(file)
        if not target_path:
          # uncachable
          continue
        if not target_path.is_file():
          # not saved, so nothing to delete
          continue
        # Now we have a file that is saved that we haven't seen before
        filesize = target_path.lstat().st_size
        if lvl <= delete_beyond:
          space_not_to_be_freed += filesize
        else:
          space_to_be_freed += filesize
          files_to_delete.append(file)
        file_md5s_seen_already.add(file['md5Checksum'])
  if len(files_to_delete) == 0:
    print(f"The cache contains no files beyond level {delete_beyond} already.")
    print("Nothing to do.")
    print("Tip: You can also run 'gdrive_cache.py clean' to clean up dangling cache files and potentially free up more space.")
    return
  pname_cache = dict()
  def format_file(file):
    if file['parent_id'] not in pname_cache:
      parent = gdrive.gcache.get_item(file['parent_id'])
      if parent:
        pname_cache[file['parent_id']] = parent['name']
      else:
        pname_cache[file['parent_id']] = "[[Unknown Folder]]"
    return f"'{file['name']}' in '{pname_cache[file['parent_id']]}'"
  confirm_and_delete(
    items=files_to_delete,
    get_path=gdrive.gcache.get_cache_path_for_file,
    format_item=format_file,
    space_to_be_freed=space_to_be_freed,
    space_not_to_be_freed=space_not_to_be_freed,
  )
  print("Tip: You can also run 'gdrive_cache.py clean' to clean up dangling cache files and potentially free up more space.")

def _open_level_in_editor(level: BackupLevel, saved_files: list[tuple[dict, Path, int]]) -> Path | None:
  if level.finder is None:
    print(f"Level {level.level} ({level.name}) is a breakpoint and adds no files of its own.")
    return None
  if not saved_files:
    print(f"Level {level.level} ({level.name}) has 0 cached files unique to it.")
    return None
  total_size = sum(size for _, _, size in saved_files)
  entries = []
  for file, local_path, size in saved_files:
    parent_id = file.get('parent_id') or (file.get('parents') or [None])[0]
    entries.append({
      'folder': gdrive.folderid_to_course_string(parent_id) if parent_id else "",
      'name': file['name'],
      'size': format_size(size),
      'bytes': size,
      'path': str(local_path),
    })
  entries.sort(key=lambda e: (-e['bytes'], e['folder'].lower(), e['name'].lower()))
  with tempfile.NamedTemporaryFile(
    mode='w',
    encoding='utf-8',
    prefix=f"gdrive_cache_lvl{level.level}_",
    suffix='.yaml',
    delete=False,
  ) as tmp:
    tmp.write(
      f"# Level {level.level} ({level.name}) — {len(entries)} cached files unique to this level ({format_size(total_size)})\n"
    )
    yaml.safe_dump(entries, tmp, sort_keys=False, allow_unicode=True)
    tmp_path = Path(tmp.name)
  print(f"Saved {len(saved_files)} files ({format_size(total_size)}) to {tmp_path}")
  editor = shlex.split(os.environ.get('EDITOR') or 'vim')
  subprocess.run([*editor, str(tmp_path)])
  return tmp_path

def list_level_files(target_level: int, cache=None, backup_levels=None):
  cache = cache or gdrive.gcache
  backup_levels = BACKUP_LEVELS if backup_levels is None else backup_levels
  if target_level not in backup_levels:
    valid = ", ".join(str(lvl) for lvl, bl in backup_levels.items() if bl.finder)
    print(f"No backup level {target_level}. Valid levels: {valid}", file=sys.stderr)
    sys.exit(1)
  target_bl = backup_levels[target_level]
  if target_bl.finder is None:
    print(f"Level {target_bl.level} ({target_bl.name}) is a breakpoint and adds no files of its own.")
    return
  seen_hashes = {None, ''}
  saved_files: list[tuple[dict, Path, int]] = []
  for lvl, bl in backup_levels.items():
    if bl.finder is None:
      continue
    if lvl > target_level:
      break
    for file in bl.finder():
      target_path = cache.get_cache_path_for_file(file)
      if not target_path:
        continue
      file_hash = _active_hash_for_item(file)
      if file_hash in seen_hashes:
        continue
      seen_hashes.add(file_hash)
      if lvl == target_level and target_path.is_file():
        saved_files.append((file, target_path, target_path.lstat().st_size))
  _open_level_in_editor(target_bl, saved_files)

def print_backup_levels_list(statistics: bool=False, cache=None, backup_levels=None):
  """`statistics` replaces the generic description with current fill level stats"""
  cache = cache or gdrive.gcache
  backup_levels = BACKUP_LEVELS if backup_levels is None else backup_levels
  print("\033[1mGoogle Drive Backup Levels\033[0m")
  print(
"""
Backing up to a level 'n' includes all levels < n, so each level includes the levels above it in the chart below.

The bold levels are semantic breakpoints which add no content themselves. You're encouraged to pick one of these levels but are welcome to pick any integer you like between 0 and 127. If new levels are added in the future, they'll be added in between the existing levels at the appropriate priority.

The current backup levels are as follows:
"""
  )
  seen_hashes = {None, ''}
  cum_sum_size = 0
  cum_sum_dl_size = 0
  saved_by_level: dict[int, list[tuple[dict, Path, int]]] = {}

  if statistics:
    print(f"\033[4m  Lvl: {'Level Name':<16}{'This Level':^27} {'Cummulative':^27}\033[0m")
  else:
    print(f"\033[4m  Lvl: {'Level Name':<16}{'Est. Size':>9} - {'Description'}\033[0m")
  for lvl, bl in backup_levels.items():
    if bl.finder is None:
      print(f"\033[1m  {lvl:3d}: {'^'+bl.name+'^':<16}{"\"" if (bl.level or statistics) else "0 B":^9} - {bl.description if not statistics else ''}\033[0m")
    else:
      files = bl.finder()
      this_level_inc_size = 0
      this_level_overlap_size = 0
      this_level_overlap_dl_size = 0
      this_level_inc_dl_size = 0
      level_saved: list[tuple[dict, Path, int]] = []
      while files:
        file = files.pop()
        target_path = cache.get_cache_path_for_file(file)
        if not target_path:
          continue
        file_hash = _active_hash_for_item(file)
        is_cached = statistics and target_path.is_file()
        cached_size = target_path.lstat().st_size if is_cached else 0
        file_size = file.get('size') or cached_size
        if file_hash in seen_hashes:
          this_level_overlap_size += file_size
          if is_cached:
            this_level_overlap_dl_size += cached_size
        else:
          this_level_inc_size += file_size
          seen_hashes.add(file_hash)
          if is_cached:
            this_level_inc_dl_size += cached_size
            level_saved.append((file, target_path, cached_size))
      if statistics:
        saved_by_level[lvl] = level_saved
      cum_sum_size += this_level_inc_size
      cum_sum_dl_size += this_level_inc_dl_size
      if statistics:
        if this_level_inc_size+this_level_overlap_size > 0:
          this_level_dl_size = float(this_level_inc_dl_size+this_level_overlap_dl_size)
          this_level_total_size = this_level_inc_size+this_level_overlap_size
          this_level_percent = f"{this_level_dl_size/this_level_total_size:.1%}"
          this_level_col = f"{this_level_percent} ({format_size(this_level_dl_size)}✓"
          this_level_missing = this_level_total_size-this_level_dl_size
          if this_level_missing > 10000:
            this_level_col += f" {format_size(this_level_missing)}𐄂"
          this_level_col += ")"
          cum_percent = f"{cum_sum_dl_size/cum_sum_size:.1%}"
          cum_col = f"{cum_percent} @ +{format_size(this_level_inc_dl_size)} / {format_size(this_level_inc_size)}"
          description = f"{this_level_col:<27} {cum_col:<27}"
        else:
          description = f"     [N/A]"
      else:
        description = f"{format_size(cum_sum_size):>9} - {bl.description}"
      print(f"  {lvl:3d}: {bl.name:<16}{description}")
  if statistics:
    print()
    while True:
      try:
        raw = input("Enter a level # to inspect in $EDITOR (or blank to quit): ").strip()
      except (EOFError, KeyboardInterrupt):
        print()
        break
      if not raw or raw.lower() in ('q', 'quit'):
        break
      if not raw.isdigit() or int(raw) not in backup_levels:
        print(f"Invalid level '{raw}'. Enter a level number from the table above.")
        continue
      lvl = int(raw)
      _open_level_in_editor(backup_levels[lvl], saved_by_level.get(lvl, []))

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(
      description="Utilities for managing gdrive's local file cache",
    )
    subparsers = parser.add_subparsers(dest="command")

    def backup_level(value):
        ivalue = int(value)
        if ivalue < 0:
          raise argparse.ArgumentTypeError(f"{value} is a negative int")
        if ivalue > 127:
          raise argparse.ArgumentTypeError(f"{ivalue} is too large to be a valid backup level. Use --list-levels to see valid levels and their meaning.")
        return ivalue

    levels = subparsers.add_parser("levels", help="Print information about the backup levels")
    levels.add_argument(
      'level',
      nargs='?',
      type=backup_level,
      default=None,
      help="List cached files saved at this specific level (and not before)",
    )
    levels.add_argument(
      '--stats',
      action="store_true",
      default=False,
      help="Instead of the description, print stats about the cache at each level"
    )

    backup = subparsers.add_parser("backup", help="Download files from Drive to the cache")
    backup.add_argument(
      "--to-level", '-l',
      required=False,
      dest="level",
      type=backup_level,
      default=None,
      help="Sets the max priority level for the files this cache should backup. Backup levels <= this value will be run.",
    )
    backup.add_argument(
      "--from-level",
      required=False,
      dest="from_level",
      default=0,
      type=int,
      help="Skip levels less than this (this run only)",
    )
    backup.add_argument(
      "--threads", "-t",
      required=False,
      default=0,
      type=int,
      help="How many files to download at the same time",
    )
    backup.add_argument(
      "--delete-beyond",
      required=False,
      dest="delete_beyond",
      default=None,
      type=int,
      help="Files that only exist in backup levels beyond this one are deleted from the cache",
    )
    backup.add_argument(
      '--leave-space-gb',
      required=False,
      dest='min_free_space',
      type=float,
      help="Stop downloading if there's fewer than this many GB left on the drive (default: 16 GB)",
    )

    sideload = subparsers.add_parser("sideload", help="Sideload files to the cache")
    sideload.add_argument("files", nargs="+", help="Files to sideload", type=Path)
    sideload.add_argument(
        "--upload-to", "-p",
        required=False,
        dest="parent_folder",
        type=str,
        default=None,
        help="Upload missing files to this Google Drive folder (link or ID). By default, missing files are ignored."
    )
    sideload.add_argument(
        "--copy",
        action="store_true",
        help="Copy files in (default: move)",
        default=False,
    )
    sideload.add_argument(
      "--recursive", "-r",
      action="store_true",
      help="Allow sideload to crawl directories",
      default=False,
    )
    sideload.add_argument(
      '--replace', '-f',
      action="store_true",
      default=False,
      help="Don't assume the existing cache files are good",
    )

    clean = subparsers.add_parser("clean", help="Clean up dangling cache files no longer referenced in the DB")
    clean_mode = clean.add_mutually_exclusive_group()
    clean_mode.add_argument(
      "--dry-run", "-n",
      action="store_true",
      default=False,
      help="Report what would be moved or deleted without modifying anything",
    )
    clean_mode.add_argument(
      "--yes", "-y",
      action="store_true",
      default=False,
      help="Perform moves and deletions without prompting for confirmation",
    )

    args = parser.parse_args()

    if not gdrive.gcache.file_cache_dir:
      gdrive.gcache.set_file_cache_dir()

    if args.command == "sideload":
      sideload_main(args.files, args.parent_folder, move=(not args.copy), recurse=args.recursive, check=args.replace)
      sys.exit(0)
    if args.command == "clean":
      clean_dangling_files(dry_run=args.dry_run, yes=args.yes)
      sys.exit(0)
    
    with yaspin(text="Loading website data..."):
      website.load()
      website.data.linked_ids = set()
      for item in website.content:
        if not item.get('external_url') and not item.get('file_links'):
          continue
        for drive_link in item.get('drive_links', []):
          website.data.linked_ids.add(
            gdrive.link_to_id(drive_link)
          )
    
    if args.command == "levels":
      if args.level is not None:
        list_level_files(args.level)
      else:
        print_backup_levels_list(statistics=args.stats)
    elif args.command == "backup":
      if args.min_free_space:
        MIN_FREE_SPACE = args.min_free_space * 1024 * 1024 * 1024
      backup_main(from_level=args.from_level, new_max_level=args.level, parallelism=args.threads, delete_beyond=args.delete_beyond)
    else:
      parser.print_help()
