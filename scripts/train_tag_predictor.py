#!/bin/python3

from collections import defaultdict
from typing import Callable
import argparse
import math
from pathlib import Path
import json
import random
import hashlib
from functools import cache
from itertools import chain
from textwrap import dedent
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from executils import reclaim_memory
from parallel_count_vectorizer import ParallelCountVectorizer

import numpy as np
from numpy.typing import ArrayLike
from sklearn.feature_extraction.text import (
    CountVectorizer,
)
from sklearn.svm import LinearSVC
from sklearn.base import BaseEstimator

import joblib
from tqdm import tqdm
from tqdm.contrib.concurrent import process_map as tqdm_process_map

from strutils import (
    prompt,
)
import website
from website import ContentFile
import gdrive_base
import gdrive
from pdfutils import readpdf
from epubutils import read_epub
import tag_predictor
from tag_predictor import (
    normalize_text,
    save_normalized_text,
    DATA_DIRECTORY,
    NORMALIZED_TEXT_FOLDER,
    NORMALIZED_DRIVE_FOLDER,
    MODELS_DIRECTORY,
    UNSTEMMING_DICT_PATH,
    TagPredictor,
    STOP_WORDS,
    flatten_youtube_metadata,
    flatten_youtube_transcript,
    get_normalized_text_for_youtube_vid,
    md_stripper,
    get_ytdata_for_ids,
)

disk_memorizor = joblib.Memory(DATA_DIRECTORY.joinpath('.cache'))

# Set this debug term to investigate how it gets used as a feature throughout our training pipeline
DEBUG_TERM = '' # always give the post-normalization (stemmed) form
DEBUG_TERM_DATA_POINTS = [] # can be inspected in your ipdb session below
if DEBUG_TERM:
  # pyrefly: ignore [missing-import]
  import ipdb

DRIVE_FOLDERS = gdrive.FOLDERS_DATA()
PUBLIC_FOLDER_FOR_PRIVATE = {
    gdrive_base.folderlink_to_id(pair['private']): gdrive_base.folderlink_to_id(pair['public'])
    for pair in DRIVE_FOLDERS.values() if pair['private'] and pair['public']
}
SLUG_FOR_PRIVATE_FOLDERID = {
    gdrive_base.folderlink_to_id(DRIVE_FOLDERS[slug]['private']): slug
    for slug in DRIVE_FOLDERS if DRIVE_FOLDERS[slug]['private']
}
CANON_TAGS = set(['an', 'sn', 'mn', 'dn', 'dhp', 'snp', 'khp', 'ea', 'da', 'ma', 'sa', 'ud', 'iti', 'snp', 'thag', 'thig'])

COURSE_TAG_WEIGHT = 2.5

@cache
def get_all_trainable_drive_folders() -> dict[str,list[str]]:
    """Returns a dict mapping tag-like slug to the gdrive folder IDs to use for it.
    
    In the normal case, this will map, e.g.
        "buddha" => [<Buddha>, <Unread (Buddha)>, <Archive (Buddha)>]
    There will be ambiguous cases.
    These will be prompted for and the answers cached."""
    buddhism_folder = gdrive_base.folderlink_to_id(DRIVE_FOLDERS['buddhism']['private'])
    world_folder = gdrive_base.folderlink_to_id(DRIVE_FOLDERS['world']['private'])
    assert buddhism_folder and world_folder
    ret = _get_trainable_drive_folders(buddhism_folder, {})
    return _get_trainable_drive_folders(world_folder, ret)

ORGANIZATIONAL_SUBFOLDERS_FILE = DATA_DIRECTORY.joinpath('organizational_subfolders.json')
ORGANIZATIONAL_SUBFOLDERS = []
if ORGANIZATIONAL_SUBFOLDERS_FILE.exists():
    ORGANIZATIONAL_SUBFOLDERS = json.loads(ORGANIZATIONAL_SUBFOLDERS_FILE.read_text())
SUBFOLDERS_IGNORE_FILE = DATA_DIRECTORY.joinpath('ignored_subfolders.json')
IGNORE_SUBFOLDERS = []
if SUBFOLDERS_IGNORE_FILE.exists():
    IGNORE_SUBFOLDERS = json.loads(SUBFOLDERS_IGNORE_FILE.read_text())
RUN_RECENTLY = True

def _get_trainable_drive_folders(this_folder:str, ret:dict[str,list[str]]) -> dict[str,list[str]]:
    slug = SLUG_FOR_PRIVATE_FOLDERID[this_folder]
    ret[slug] = [this_folder]
    subfolders = gdrive.gcache.get_subfolders(this_folder, include_shortcuts=False)
    for subfolder in subfolders:
        if subfolder['id'] in IGNORE_SUBFOLDERS:
            continue
        name = subfolder['name']
        if 'unread' in name.lower() or 'archive' in name.lower() or subfolder['id'] in ORGANIZATIONAL_SUBFOLDERS:
            if subfolder['id'] in SLUG_FOR_PRIVATE_FOLDERID:
                assert 'unread' not in name.lower() and 'archive' not in name.lower(), f"Why did we give slug {SLUG_FOR_PRIVATE_FOLDERID[subfolder['id']]} to folder named \"{subfolder['name']}\""
                print(f"Removing {SLUG_FOR_PRIVATE_FOLDERID[subfolder['id']]} folder {subfolder['id']} from {ORGANIZATIONAL_SUBFOLDERS_FILE}...")
                ORGANIZATIONAL_SUBFOLDERS.remove(subfolder['id'])
                ORGANIZATIONAL_SUBFOLDERS_FILE.write_text(json.dumps(ORGANIZATIONAL_SUBFOLDERS))
            ret[slug].append(subfolder['id'])
            continue
        if subfolder['id'] not in SLUG_FOR_PRIVATE_FOLDERID:
            print(f"Folder {slug}/\"{subfolder['name']}\" isn't in the hierarchy.")
            new_slug = input("Add it as slug (blank for no): ")
            if new_slug:
                public_folder = input("Public folder link: ").split('?')[0]
                gdrive.add_tracked_folder(new_slug, public_folder, gdrive_base.FOLDER_LINK_PREFIX+subfolder['id'])
                SLUG_FOR_PRIVATE_FOLDERID[subfolder['id']] = new_slug
            else:
                if prompt(f"Consider this folder a part of {slug}? (y=merge, n=ignore) "):
                    ORGANIZATIONAL_SUBFOLDERS.append(subfolder['id'])
                    ORGANIZATIONAL_SUBFOLDERS_FILE.write_text(json.dumps(ORGANIZATIONAL_SUBFOLDERS))
                    ret[slug].append(subfolder['id'])
                else:
                    IGNORE_SUBFOLDERS.append(subfolder['id'])
                    SUBFOLDERS_IGNORE_FILE.write_text(json.dumps(IGNORE_SUBFOLDERS))
                    ret[slug].append(subfolder['id'])
                continue
        ret = _get_trainable_drive_folders(subfolder['id'], ret)
    return ret

@cache
def get_drive_folder_heirarchy() -> dict[str, dict[str, list[str]]]:
    """returns a mapping from slug to {'ancestors': [], 'children': [], 'descendants': []}"""
    root_folder = gdrive_base.folderlink_to_id(DRIVE_FOLDERS['root']['private'])
    assert root_folder
    
    drive_map = dict()
    return _get_drive_folder_heirarchy(root_folder, [], drive_map)

def _get_drive_folder_heirarchy(this_folder_id:str, ancestors: list[str], drive_map: dict[str, dict]):
    this_folder = {
        'ancestors': ancestors,
        'children': [],
        'descendants': [],
    }
    drive_map[SLUG_FOR_PRIVATE_FOLDERID[this_folder_id]] = this_folder
    this_folder_slug = SLUG_FOR_PRIVATE_FOLDERID[this_folder_id]
    all_children = gdrive.gcache.get_subfolders(this_folder_id, include_shortcuts=False)
    for child_folder in all_children:
        child_id = child_folder['id']
        child_slug = SLUG_FOR_PRIVATE_FOLDERID.get(child_id)
        if not child_slug:
            continue
        this_folder['children'].append(child_slug)
        this_folder['descendants'].append(child_slug)
        for daddy in ancestors:
            drive_map[daddy]['descendants'].append(child_slug)
        drive_map = _get_drive_folder_heirarchy(
            child_id,
            ancestors+[this_folder_slug],
            drive_map,
        )
    return drive_map

FILE_FIELDS = 'id,name,shortcutDetails,size,mimeType,properties'
TRAINABLE_MIMETYPES = set([
    'application/pdf',
    'application/epub+zip',
    'application/vnd.google-apps.document',
])

@cache
def get_all_trainable_files_in_folders(verbose=False) -> list[dict]:
    """Cached list of PDFs in folders (follows file links)

    Args:
        trainable_folders: either a dict of lists or a flat list of folders
    
    Returns: a list of Google Drive JSON objects
    """
    ret = []
    trainable_folders = get_all_trainable_drive_folders()
    if isinstance(trainable_folders, dict):
        if isinstance(next(iter(trainable_folders.values())), list):
            trainable_folders = [item for sublist in trainable_folders.values() for item in sublist]
        else:
            trainable_folders = list(trainable_folders.values())
    wrapper = lambda a: a
    print("Getting all trainable files from drive...")
    if not verbose:
        wrapper = tqdm
    for folderid in wrapper(trainable_folders):
        files = _get_trainable_files_in_folder(folderid, verbose)
        for file in files:
            file['size'] = int(file.get('size', 0))
            file['parent'] = folderid
        ret.extend(files)
    return ret

@disk_memorizor.cache(
    cache_validation_callback=joblib.expires_after(days=14),
    ignore=['verbose'],
    verbose=0,
)
def _get_trainable_files_in_folder(folderid, verbose):
    ret = []
    if verbose:
        print(f"Finding trainable files in {folderid}...")
        f_t = 0
    query = " AND ".join([
        f"parent_id='{folderid}'",
        "("+" OR ".join([
            f"mime_type='{t}'" for t in
            TRAINABLE_MIMETYPES
        ])+")",
    ])
    shortcutIds = set()
    for file in gdrive.gcache.sql_query(query, tuple()):
        if file['mimeType'] in TRAINABLE_MIMETYPES:
            ret.append(file)
            if verbose:
                f_t += 1
        elif file['mimeType'] == 'application/vnd.google-apps.shortcut':
            if file['shortcutDetails']['targetMimeType'] in TRAINABLE_MIMETYPES:
                shortcutIds.add(file['shortcutDetails']['targetId'])
        else:
            raise TypeError(f"GDrive returned a file of unexpected mimeType {file['mimeType']}")
    if verbose:
        print(f"  Found {f_t} files directly in the folder")
        print(f"  and {len(shortcutIds)} shortcuts")
        f_t = 0
    if len(shortcutIds) == 0:
        return ret
    publicfolder = PUBLIC_FOLDER_FOR_PRIVATE.get(folderid)
    if publicfolder:
        if verbose:
            print("  Looking for the shortcut targets in the public folder...")
        query = " AND ".join([
            f"parent_id='{publicfolder}'",
            "("+" OR ".join([
                f"mime_type='{t}'"
                for t in TRAINABLE_MIMETYPES
            ])+")",
        ])
        for file in gdrive.gcache.sql_query(query, tuple()):
            if file['mimeType'] == 'application/vnd.google-apps.shortcut':
                shortcutIds.add(file['shortcutDetails']['targetId'])
            if file['id'] in shortcutIds:
                shortcutIds.remove(file['id'])
                ret.append(file)
                if verbose:
                    f_t += 1
        if verbose:
            print(f"  Found {f_t} targets there")
    elif verbose:
        print("  no public folder known to check for the shortcuts")
    if verbose:
        print(f"  Had to load {len(shortcutIds)} targets individually")
    return ret + gdrive.gcache.get_items(list(shortcutIds))

def get_folder_to_tag_mapping():
    """Given a parent id, what tag does this file belong to?"""
    trainable_folders = get_all_trainable_drive_folders()
    return {
        folder: tag
        for tag in trainable_folders.keys()
        for folder in trainable_folders[tag]
    }

@disk_memorizor.cache(
    cache_validation_callback=joblib.expires_after(days=14),
    verbose=0,
)
def get_trainable_gfiles_from_site():
    exclude = get_all_trainable_files_in_folders()
    website.load()
    exclude = {f['id'] for f in exclude}
    additionals = []
    for content in website.content:
        if content.category == 'av':
            continue
        dlinks = content.get('drive_links', [])
        for i in range(len(dlinks)):
            dlink = dlinks[i]
            format = content.formats[i]
            if format not in ['epub', 'pdf']:
                continue
            gid = gdrive_base.link_to_id(dlink)
            if gid and gid not in exclude:
                additionals.append(gid)
    print(f"Fetching {len(additionals)} addition Google Files from the webiste...")
    additionals = gdrive.gcache.get_items(additionals)
    ret = []
    for f in additionals:
        if f['mimeType'] not in TRAINABLE_MIMETYPES:
            continue
        f['size'] = int(f['size'])
        f['parent'] = '1Hb3_iSK9ISvY9BbSM-gkjWgKF3eVkiLi'
        ret.append(f)
    return ret

def extract_all_youtube_ids(all_the_google_drive_files:list[dict]=None, tag_for_folder:dict=None) -> dict[str, list[tuple[str,float|int]]]:
    """The eponomous ids are the keys of the returned dict, the values are the tag tuples as needed by the YouTubeDataSource"""
    ret = dict() # mapping id to tags
    website.load()
    for content in website.content:
        if not (content.external_url and 'youtu' in content.external_url):
            continue
        if 'list' in content.external_url:
            continue # TODO handle playlistst?
        ytid = gdrive.yt_url_to_id_re.search(content.external_url)
        if not ytid:
            continue
        ytid = ytid.groups()[0]
        tags = []
        if content.course:
            tags.append((content.course, COURSE_TAG_WEIGHT))
        if content.tags:
            tags.extend(((t,1) for t in content.tags))
        if ytid in ret:
            raise RuntimeError("Duplicate YTID Found in website: " + ytid)
        ret[ytid] = tags
    if all_the_google_drive_files and tag_for_folder:
        for file in all_the_google_drive_files:
            props = file.get('properties')
            if not props:
                continue
            url = props.get('url')
            if not url:
                continue
            ytid = gdrive.yt_url_to_id_re.search(url)
            if not ytid:
                continue
            ytid = ytid.groups()[0]
            if ytid in ret:
                continue
            tag = tag_for_folder.get(file['parent'])
            ret[ytid] = [(tag, 1)]
    elif all_the_google_drive_files or tag_for_folder:
        raise ValueError("Please supply both files and tagmap to extract YTIDs")
    return ret

PDF_TEXT_FOLDER = DATA_DIRECTORY.joinpath('rawpdftext')
if not PDF_TEXT_FOLDER.exists():
    PDF_TEXT_FOLDER.mkdir()
EPUB_TEXT_FOLDER = DATA_DIRECTORY.joinpath('rawepubtext')
if not EPUB_TEXT_FOLDER.exists():
    EPUB_TEXT_FOLDER.mkdir()

def build_unstemming_dictionary(target_sample_size:float=5_000_000, write_to_file: bool = True) -> dict[str, str]:
    # maps stems to words to counts
    word_counts = defaultdict(lambda: defaultdict(int))
    text_files = list(PDF_TEXT_FOLDER.iterdir())
    text_files.extend(list(EPUB_TEXT_FOLDER.iterdir()))
    text_files = [fp for fp in text_files if fp.suffix == '.txt']
    target_sample_size *= 1.05 # empiracly derived based on 10% of our .txt files being small
    target_words_per_file = math.ceil(target_sample_size / len(text_files))
    for fp in tqdm(text_files, desc='Reading', unit='f'):
        if not fp.is_file():
            continue
        raw_text = fp.read_text()
        raw_text = raw_text.split()
        if len(raw_text) > target_words_per_file:
            raw_text = random.sample(raw_text, target_words_per_file)
        for word in raw_text:
            word_counts[normalize_text(word)][word] += 1
    ret = dict()
    for stem, freqs in tqdm(word_counts.items(), desc='Counting', unit='w', total=len(word_counts)):
        max_count = 0
        top_word = stem
        for word, n in freqs.items():
            if n > max_count:
                max_count = n
                top_word = word
        if top_word != stem:
            ret[stem] = top_word
    if write_to_file:
        joblib.dump(ret, UNSTEMMING_DICT_PATH, compress=6)
    return ret
    

def save_pdf_text_for_drive_file(drivefile: dict, overwrite=False, in_memory_filesize_limit=0):
    _save_text_for_drive_file(
        drivefile,
        overwrite,
        in_memory_filesize_limit,
        PDF_TEXT_FOLDER,
        'pdf',
        readpdf,
    )

def save_epub_text_for_drive_file(drivefile: dict, overwrite=False, in_memory_filesize_limit=0):
    _save_text_for_drive_file(
        drivefile,
        overwrite,
        in_memory_filesize_limit,
        EPUB_TEXT_FOLDER,
        'epub',
        read_epub,
    )

def _save_text_for_drive_file(
    drivefile: dict,
    overwrite: bool,
    in_memory_filesize_limit: int,
    text_folder: Path,
    extension: str,
    reader_func: Callable,
):
    name = f"{drivefile['id']}.txt"
    incompleterawtextfile = text_folder.joinpath(f"{name}.incomplete")
    completerawtextfile = text_folder.joinpath(name)
    normalizedtextfile = NORMALIZED_TEXT_FOLDER.joinpath(f"{drivefile['id']}.pkl")
    if (not overwrite) and normalizedtextfile.exists():
        return
    try:
        if not completerawtextfile.exists():
            hashval = drivefile.get('md5Checksum')
            if hashval and gdrive.gcache.file_cache_dir:
                orig_file = gdrive.gcache.file_cache_dir / hashval[:2] / f"{hashval[2:]}.{extension}"
                orig_file.parent.mkdir(exist_ok=True)
            else:
                orig_file = text_folder.joinpath(f"{drivefile['id']}.{extension}")
            pdffile = None
            if not orig_file.exists():
                if int(drivefile['size']) < in_memory_filesize_limit:
                    pdffile = gdrive_base.get_file_contents(drivefile['id'], verbose=False)
                else:
                    gdrive_base.download_file(drivefile['id'], orig_file, verbose=False)
            if not pdffile:
                pdffile = orig_file
            incompleterawtextfile.write_text(reader_func(pdffile))
            incompleterawtextfile.rename(completerawtextfile)
        text = normalize_text(completerawtextfile.read_text())
        save_normalized_text(drivefile['id'], text)
    except Exception as e:
        print(f"Warning! There was an error downloading and parsing {drivefile['id']}:")
        print(e)
        normalizedtextfile.write_bytes(b'\x80\x04N.') # mark as no data

def save_all_drive_texts(parallelism=16, sample_size=None, min_size=0, max_size=150000000, all_files=None):
    """If sample_size is None, goes from smaller to larger files,
    otherwise a random sample is chosen
    
    If this task is interupted, please `rm *.incomplete`
    """
    if not all_files:
        all_files = get_all_trainable_files_in_folders()
        all_files += get_trainable_gfiles_from_site()
    # restore the cache from Google Drive first
    gdrive.download_folder_contents_to(NORMALIZED_DRIVE_FOLDER, NORMALIZED_TEXT_FOLDER, parallelism=parallelism)
    all_files = [
        file for file in all_files if
        file['mimeType'] in ['application/pdf', 'application/epub+zip'] and
        file['size'] <= max_size and
        file['size'] >= min_size and
        (not NORMALIZED_TEXT_FOLDER.joinpath(f"{file['id']}.pkl").exists())
    ]
    if len(all_files) == 0:
        return
    if sample_size and sample_size<len(all_files):
        all_files = random.sample(all_files, sample_size)
    else:
        random.shuffle(all_files)
    pdf_files = [file for file in all_files if file['mimeType'] == 'application/pdf']
    epub_files = [file for file in all_files if file['mimeType'] == 'application/epub+zip']
    del all_files
    if len(pdf_files) > 0:
        print(f"Downloading {len(pdf_files)} pdfs and extracting their text...")
        tqdm_process_map(
            save_pdf_text_for_drive_file,
            pdf_files,
            max_workers=parallelism,
            chunksize=1,
        )
    if len(epub_files) > 0:
        print(f"Downloading {len(epub_files)} epubs and extracting their text...")
        tqdm_process_map(
            save_epub_text_for_drive_file,
            epub_files,
            max_workers=parallelism,
            chunksize=1,
        )


class DataPoint():
    """A single (item, tag) training entry holding up to two normalized texts:
    `title_only` (so the classifier learns to classify title/filename-only inputs)
    and `full_training_text` (body + weighted title, or '' if body is empty).
    """
    __slots__ = (
        'title_only',
        'full_training_text',
        'tag',
        'confidence',
        'training_rows',
    )

    def __init__(
        self,
        title_only=None,
        full_training_text=None,
        tag=None,
        confidence=1.0,
    ) -> None:
        self.title_only = title_only or ''
        self.full_training_text = full_training_text or ''
        self.tag = tag
        self.confidence = confidence
        self.training_rows = ()

    def set_training_rows(self, title_row: int, full_text_row: int, indptr):
        """Precomputes non-empty training rows and sample weights from the CSR matrix.
        
        In a CSR matrix, (indptr[r+1] - indptr[r]) gives the non-zero count (nnz),
        i.e. the number of vocabulary terms present in that text. Texts with 0
        vocabulary words are filtered out.
        
        Each valid text receives a training weight of:
            sample_weight = confidence * log(1 + vocab_word_count)
        """
        rows = []
        for row_idx in (title_row, full_text_row):
            vocab_word_count = int(indptr[row_idx + 1] - indptr[row_idx])
            if vocab_word_count > 0:
                rows.append((row_idx, self.confidence * math.log(1 + vocab_word_count)))
        self.training_rows = tuple(rows)

    def free_raw_text(self):
        self.title_only = None
        self.full_training_text = None

    def get_tag(self):
        return self.tag

    def get_confidence(self):
        return self.confidence

class DataSource:
    def __init__(self) -> None:
        self.data = []
        self.folders = get_all_trainable_drive_folders()
    
    def load_data(self):
        raise NotImplementedError()

    def get_all_datapoints(self) -> list[DataPoint]:
        if not self.data:
           self.load_data()
        return self.data

    def tags_for_wc(self, wc: ContentFile) -> list[tuple]:
        if wc.course in self.folders:
            tags = [(wc.course, COURSE_TAG_WEIGHT)]
        else:
            tags = []
        for t in wc.get('tags',[]):
            if wc.category == "canon" and t in CANON_TAGS:
                continue
            if t in self.folders:
                tags.append((t, 1))
        return tags

    def add_datapoints(self, title: str, content: str, tags: list[tuple], confidence=1.0, normalize=True, title_weight=4):
        if len(tags) == 0 or not (title or content):
            return
        weight = sum([t[1] for t in tags])
        if weight * confidence <= 0:
            return
        weight = confidence / weight
        if normalize:
            title = normalize_text(title)
            content = normalize_text(content)
        if DEBUG_TERM and title and ((content and DEBUG_TERM in content) or DEBUG_TERM in title):
            DEBUG_TERM_DATA_POINTS.append((
                title,
                tags,
                confidence,
            ))
        title_only = title or ''
        full_training_text = (
            content + int(title_weight) * (' ' + title_only)
            if content
            else ''
        )
        for tag in tags:
            self.data.append(
                DataPoint(
                    title_only=title_only,
                    full_training_text=full_training_text,
                    tag=tag[0],
                    confidence=weight*tag[1],
                )
            )

class WebsiteDataSource(DataSource):
    def __init__(
        self,
    ) -> None:
        super().__init__()

    def load_data(self):
        print("Loading website tags...")
        website.load()
        for tag in tqdm(website.tags):
            self.add_datapoints(
                title=md_stripper(tag.content) + (" " + tag.title) * 4,
                content='',
                tags=[(tag.slug, 1)],
                confidence=10,
            )
        print("Loading website content...")
        for wc in tqdm(website.content):
            content = md_stripper(wc.content)
            if wc.category == 'canon':
                self.add_datapoints(
                    title=wc.title + ' ' + content,
                    content='',
                    tags=self.tags_for_wc(wc),
                )
            else:
                self.add_datapoints(
                    title=wc.title,
                    content=content,
                    tags=self.tags_for_wc(wc),
                )

class YouTubeDataSource(DataSource):
    def __init__(self) -> None:
        super().__init__()
    
    def load_data(self):
        ytids = extract_all_youtube_ids(
            get_all_trainable_files_in_folders(),
            self.folders
        )
        ytvideos = get_ytdata_for_ids(ytids)
        print("Loading YouTube DataPoints...")
        for vid in tqdm(ytvideos):
            self.add_datapoints(
                title=flatten_youtube_metadata(vid),
                content=flatten_youtube_transcript(vid['transcript']) if isinstance(vid['transcript'], list) else '',
                tags=ytids[vid['id']],
                title_weight=1,
            )

class GoogleDriveFilesDataSource(DataSource):
    def __init__(
        self,
        unread_confidence=0.2,
        use_site_tags=True,
        download_threads=6,
        download_max_size=3000000,
    ) -> None:
        super().__init__()
        self.use_site_tags = use_site_tags
        self.unread_confidence = unread_confidence
        self.download_max_size = download_max_size
        self.download_threads = download_threads

    def load_data(self):
        website.load()
        tag_for_folder = get_folder_to_tag_mapping()
        all_files = get_all_trainable_files_in_folders()
        content_for_gdid = {}
        if self.use_site_tags:
            all_files = list(all_files) + get_trainable_gfiles_from_site()
            content_for_gdid = {
                gdrive_base.link_to_id(link): content
                for content in website.content
                for link in content.get('drive_links',[])
            }
        save_all_drive_texts(
            all_files=all_files,
            max_size=self.download_max_size,
            parallelism=self.download_threads,
        )
        print("Building Google Drive DataPoints...")
        for file in tqdm(all_files):
            content = ''
            if file['id'] in content_for_gdid:
                wc = content_for_gdid[file['id']]
                tags = self.tags_for_wc(wc)
            else:
                tags = [(tag_for_folder[file['parent']], 1)]
            if not tags:
                continue
            fp = NORMALIZED_TEXT_FOLDER.joinpath(f"{file['id']}.pkl")
            if fp.exists():
                content = joblib.load(fp)
            title = normalize_text(file['name'])
            self.add_datapoints(
                title,
                content,
                tags,
                confidence=1.0 \
                    if self.folders[tags[0][0]][0] == file['parent'] \
                    else self.unread_confidence,
                normalize=False,
            )
        reclaim_memory()

def build_vectorizer(
    X_raw: list[str],
    stop_words: list[str],
    min_df: int,
    max_workers: int | None = None,
) -> tuple[CountVectorizer, ArrayLike]:
    print("  Hashing the input data...")
    hasher = hashlib.md5(usedforsecurity=False)
    for s in tqdm(chain(X_raw, stop_words), total=len(X_raw) + len(stop_words)):
        hasher.update(s.encode())
    hasher.update(str(min_df).encode())
    hashval = hasher.hexdigest()
    vocabfile = DATA_DIRECTORY.joinpath('vocab_cache')
    vocabfile.mkdir(exist_ok=True)
    X_file = vocabfile.joinpath(hashval+'.X_raw.pkl')
    vocabfile = vocabfile.joinpath(hashval+'.vocab.pkl')
    if vocabfile.exists():
        print("  CountVectorizer cache hit")
        vocab = joblib.load(vocabfile)
        ret = CountVectorizer(
            lowercase=False,
            vocabulary=vocab,
            dtype=np.int32,
        )
        ret.transform([]) # prime the pump
        if X_file.exists():
            return (ret, joblib.load(X_file))
        print("  But transform miss :/ (Loading...)")
        procer = ParallelCountVectorizer(
            lowercase=False,
            vocabulary=vocab,
            dtype=np.int32,
            max_workers=max_workers,
        )
        X_matrix = procer.transform(X_raw)
        del procer
        joblib.dump(X_matrix, X_file, compress=4)
        reclaim_memory()
        return (ret, X_matrix)
    print("  CountVectorizer cache miss (loading)...")
    if not RUN_RECENTLY:
        for fp in DATA_DIRECTORY.joinpath('vocab_cache').glob("*.pkl"):
            fp.unlink()
    procer = ParallelCountVectorizer(
        lowercase=False, # already lowered
        stop_words=stop_words,
        min_df=min_df,
        dtype=np.int32,
        max_workers=max_workers,
    )
    X_matrix = procer.fit_transform(X_raw)
    print("  Computed. Saving to disk...")
    vocab = procer.vocabulary_
    del procer
    joblib.dump(vocab, vocabfile, compress=2)
    joblib.dump(X_matrix, X_file, compress=4)
    ret = CountVectorizer(lowercase=False, vocabulary=vocab, dtype=np.int32)
    ret.transform([]) # prime the pump
    reclaim_memory()
    return (
        ret,
        X_matrix,
    )

class OBUTopicClassifier:
    """
    Given a list of DataSources, learns a mapping from arbitrary strings to topic slugs.
    This is useful for automatically sorting unseen items into appropriate Unread folders.

    Usage
    -------
    classifier = OBUTopicClassifier(WebsiteDataSource())
    classifier.train()
    model_fp = MODELS_DIRECTORY.joinpath('small.pkl')
    classifier.save_as(model_fp)
    predictor = TagPredictor.load(model_fp)
    # Or can pass the data directly via:
    predictor = TagPredictor(classifier.vectorizer_.vocabulary_, classifier.classifiers_)
    predictions = predictor.predict(['Introduction to Buddhism', 'How to Meditate: A Guide to Peace'])
    # should return ^ ['buddhism', 'meditation']
    """
    def __init__(
        self,
        data_sources: list[DataSource] = [],
        min_df=15, # filter vocab rarer than this
        min_points: int = 50, # tags with less than this many data points will be filtered out
        max_depth: int = 10, # tags at this level will be considered leaf nodes
        base_classifier: BaseEstimator = None,
        max_workers: int = 4,
    ) -> None:
        self.data_sources = data_sources
        self.min_points = min_points
        self.min_df = min_df
        self.max_depth = max_depth
        self.max_workers = max_workers
        # Two Main options for Classifier here: Logit or SVMs
        # for LogisticRegression, just set (max_iter=300) and keep the rest default
        # solver='saga' penalty='elasticnet' l1_ratio=0.5 performed slightly better in CV
        # but it proved too slow to train and impossible to parallelize :\
        # GradientBoosting significantly underperformed (as expected)
        # SVC Cross Validation suggested C=0.1 regularization but YT test data disagreed
        # see a couple hundred lines below for a performance summary against a holdout
        self.base_classifier = base_classifier if base_classifier is not None else LinearSVC(
            dual='auto', # suppress annoying warning hehe
        )
    
    def train(self, max_workers: int | None = None):
        """The big main function"""
        workers = max_workers or self.max_workers
        if workers < 1 or DEBUG_TERM:
          workers = 1
        self._load_data()
        self._count_words(max_workers=workers)
        self._prepare_training_index()

        to_train = self._find_reachable_nodes()
        scheduled = set(slug for slug, _ in to_train)
        self.classifiers_ = dict()

        print(f"Training node classifiers across {workers} worker threads ({len(to_train)} nodes queued)...")
        with ThreadPoolExecutor(max_workers=workers) as executor:
            active_futures = {} # Future -> (slug, cur_level)

            while to_train or active_futures:
                # Dispatch pending tasks
                while to_train:
                    slug, cur_level = to_train.pop(0) # FIFO queue order (breadth-first)
                    if slug in self.classifiers_:
                        continue
                    if cur_level >= self.max_depth:
                        print(f"WARNING: Considering {slug} a leaf node due to depth level {cur_level}")
                        self.classifiers_[slug] = tag_predictor.ZeroLearningClassifier(label=slug)
                        continue

                    future = executor.submit(self.train_node, slug)
                    active_futures[future] = (slug, cur_level)

                if active_futures:
                    done, _ = wait(active_futures.keys(), return_when=FIRST_COMPLETED)
                    for future in done:
                        slug, cur_level = active_futures.pop(future)
                        classifier = future.result()
                        self.classifiers_[slug] = classifier
                        for child_slug in getattr(classifier, 'classes_', []):
                            if child_slug not in self.classifiers_ and child_slug not in scheduled:
                                scheduled.add(child_slug)
                                to_train.append((child_slug, cur_level + 1))
                        if getattr(classifier, 'N_', 0) >= 2000:
                            reclaim_memory()

        reclaim_memory()
        return self

    def _load_data(self):
        self.drive_map = get_drive_folder_heirarchy()
        self.all_the_data_ = []
        for datasource in self.data_sources:
            self.all_the_data_.extend(datasource.get_all_datapoints())
        print("Sorting the datapoints...")
        self.all_the_data_.sort(key=lambda a: a.full_training_text)
        reclaim_memory()
    
    def _count_words(self, max_workers: int | None = None):
        print("Counting all the words across the entire dataset...")
        X_raw = []
        for datapoint in self.all_the_data_:
            X_raw.append(datapoint.title_only)
            X_raw.append(datapoint.full_training_text)
        shape = len(X_raw)
        self.vectorizer_, X_raw = build_vectorizer(
            X_raw,
            sorted([w for w in STOP_WORDS if w]),
            self.min_df,
            max_workers=max_workers or self.max_workers,
        )
        if X_raw.shape[0] != shape:
            raise RuntimeError("build_vectorizer mangled the X_raw length?")
        self.X_raw_ = X_raw
        indptr = X_raw.indptr
        for i, dp in enumerate(self.all_the_data_):
            dp.set_training_rows(title_row=2 * i, full_text_row=2 * i + 1, indptr=indptr)
            dp.free_raw_text()
        reclaim_memory()

    def _prepare_training_index(self):
        print("Indexing training rows by tag and freeing raw datapoints to reclaim RAM...")
        self.tag_rows_ = defaultdict(list)
        self.tag_weights_ = defaultdict(list)
        for dp in self.all_the_data_:
            t = dp.get_tag()
            for r, w in dp.training_rows:
                self.tag_rows_[t].append(r)
                self.tag_weights_[t].append(w)

        # Free all DataPoint objects from Python heap and trim RAM
        for datasource in self.data_sources:
            datasource.data.clear()
        del self.all_the_data_
        reclaim_memory()

    def _get_tag_point_count(self, tag: str) -> int:
        """Total sample points for a tag and all its descendants."""
        descendants = self.drive_map.get(tag, {}).get('descendants', [])
        relevant_tags = set([tag] + descendants)
        return sum(len(self.tag_rows_.get(t, ())) for t in relevant_tags)

    def _is_qualifying_child(self, child: str) -> bool:
        return self._get_tag_point_count(child) >= self.min_points

    def _get_qualifying_children(self, tag: str) -> list[str]:
        """Returns direct children of tag that meet the min_points threshold (including descendants)."""
        children = self.drive_map.get(tag, {}).get('children', [])
        return [
            child for child in children
            if self._is_qualifying_child(child)
        ]

    def _find_reachable_nodes(self) -> list[tuple[str, int]]:
        """Determine all reachable nodes and their depths upfront."""
        to_train = []
        queue = [('root', 0)]
        visited = set(['root'])

        while queue:
            slug, level = queue.pop(0)
            to_train.append((slug, level))
            if level >= self.max_depth:
                continue

            for child in self._get_qualifying_children(slug):
                if child not in visited:
                    visited.add(child)
                    queue.append((child, level + 1))

        return to_train

    def _get_training_data_for_tags(self, tags: set[str]) -> tuple[list[int], list[float]]:
        """Returns (row_indices, sample_weights) for a set of tags from the precomputed index"""
        rows = []
        w = []
        for t in tags:
            if t in self.tag_rows_:
                rows.extend(self.tag_rows_[t])
                w.extend(self.tag_weights_[t])
        return (rows, w)

    def _build_training_data(self, tag: str) -> tuple[list[int], list[float], list[str], list[str]]:
        """Assembles (row_indices, sample_weights, labels, qualifying_children) for a node."""
        ancestors = self.drive_map.get(tag, {}).get('ancestors', [])
        relevant_tags = set([tag] + ancestors)
        row_indices, w = self._get_training_data_for_tags(relevant_tags)
        y = [tag] * len(w)
        qualifying_children = self._get_qualifying_children(tag)
        qualifying_set = set(qualifying_children)

        children = self.drive_map.get(tag, {}).get('children', [])
        for child in children:
            descendants = self.drive_map.get(child, {}).get('descendants', [])
            relevant_tags = set([child] + descendants)
            child_rows, child_w = self._get_training_data_for_tags(relevant_tags)
            row_indices.extend(child_rows)
            w.extend(child_w)
            if child in qualifying_set:
                y.extend([child] * len(child_w))
            else:
                y.extend([tag] * len(child_w))

        return row_indices, w, y, qualifying_children

    def train_node(self, tag:str) -> BaseEstimator:
        print(f"[{tag}] Building training job...")
        row_indices, w, y, qualifying_children = self._build_training_data(tag)
        child_count = len(qualifying_children)
        if child_count > 0:
            node_classifier = tag_predictor.OBUNodeClassifier(
                min_df=self.min_df,
                base_classifier=self.base_classifier,
                for_node=tag,
            )
        else:
            print(f"[{tag}] Nothing to learn (leaf node)")
            return tag_predictor.ZeroLearningClassifier(label=tag)
        X = self.X_raw_[row_indices]
        print(f"[{tag}] Training classifier on {len(y)} samples ({child_count} child classes)...")
        start_time = time.time()
        ret = node_classifier.fit(X, y, sample_weight=w)
        elapsed = time.time() - start_time
        print(f"[{tag}] ✅ Classifier trained in {elapsed:.1f}s")
        if DEBUG_TERM:
            import numpy as np
            idx = self.vectorizer_.vocabulary_.get(DEBUG_TERM)
            print(f"  Idx of '{DEBUG_TERM}' is {idx}")
            drp_mask = (X[:, idx] > 0).toarray().ravel()
            print(f"  We have {np.sum(drp_mask)}/{len(y)} samples with it")
            masked_y = np.asarray(y)[drp_mask]
            masked_w = np.asarray(w)[drp_mask]
            unique_labels, group_indices = np.unique(masked_y, return_inverse=True)
            weights_by_label = np.bincount(group_indices, weights=masked_w)
            total_w_by_y = dict(zip(unique_labels, weights_by_label))
            print(f"  Total weights by class = {total_w_by_y}")
            t_idx = ret.pipeline_.named_steps['filter_rare_words'].transform_feature_index(idx)
            if t_idx:
                clsfy: LinearSVC = ret.pipeline_.named_steps['classifier']
                if len(clsfy.classes_) == 2:
                  print(f"  Learned to diff {clsfy.classes_} by '{DEBUG_TERM}' with coef = {clsfy.coef_[0][t_idx]}")
                else:
                  for i in range(len(clsfy.classes_)):
                    print(f"  Associated '{DEBUG_TERM}' with {clsfy.classes_[i]} at coef = {clsfy.coef_[i][t_idx]}")
            else:
                print(f"  The sparse feature selector dropped '{DEBUG_TERM}'")
            ipdb.set_trace()
        return ret

    def save_as(self, filepath: Path | str):
        """Save only the essential data to a pickle file (.pkl)"""
        if Path(filepath).exists():
            Path(filepath).replace(str(filepath)+'.prev')
        joblib.dump((self.vectorizer_.vocabulary_, self.classifiers_), filepath)


def report_model_score_against_youtube_data(model:TagPredictor, gdrive_also=True):
    if gdrive_also:
        yt_tags = extract_all_youtube_ids(
            get_all_trainable_files_in_folders(),
            get_folder_to_tag_mapping(),
        )
    else:
        yt_tags = extract_all_youtube_ids()
    for k in yt_tags:
        yt_tags[k] = [t[0] for t in yt_tags[k]]
    video_data = get_ytdata_for_ids([ytid for ytid in yt_tags.keys() if yt_tags[ytid]])
    print(f"Analyzing predictions for {len(video_data)} videos...")
    X_test = [get_normalized_text_for_youtube_vid(vid) for vid in video_data]
    y_pred = model.predict(X_test, normalized=True)
    #  Report on a tier:
    # S tier = first tag match
    # A tier = pred in tags
    # B tier = pred in first tag ancestors
    # C tier = pred in any tag ancestor
    # D tier = pred in any tag descendant
    # E tier = pred unrelated entirely
    vid_bins = {t: [] for t in 'sabcde'}
    drive_map = get_drive_folder_heirarchy()
    for i in range(len(video_data)):
        vid = video_data[i]
        pred = y_pred[i]
        tags = yt_tags[vid['id']]
        vid['prediction'] = pred
        vid['tags'] = tags
        if pred == tags[0]:
            vid_bins['s'].append(vid)
            continue
        if pred in tags:
            vid_bins['a'].append(vid)
            continue
        if pred in drive_map.get(tags[0],{'ancestors': []})['ancestors']:
            vid_bins['b'].append(vid)
            continue
        for tag in tags[1:]:
            if pred in drive_map.get(tag,{'ancestors':[]})['ancestors']:
                vid_bins['c'].append(vid)
                break
        if vid in vid_bins['c']:
            continue
        for tag in tags:
            if tag not in drive_map:
                continue
            if pred in drive_map[tag]['descendants']:
                vid_bins['d'].append(vid)
                break
            p = drive_map[tag]['ancestors'][-1]
            if pred in drive_map[p]['children']:
                vid_bins['d'].append(vid)
                break
        if vid not in vid_bins['d']:
            vid_bins['e'].append(vid)
    s = len(video_data)
    print(
        dedent(f"""\
               Analysis Complete!
               Of the {s} videos, their predicted tags break down as follows:
               S Tier (first tag match): {len(vid_bins['s'])/s:2.1%}
               A Tier (tag match):       {len(vid_bins['a'])/s:2.1%}
               B Tier (ancestor match):  {len(vid_bins['b'])/s:2.1%}
               C Tier (any tag ancestor):{len(vid_bins['c'])/s:2.1%}
               D Tier (direct relative): {len(vid_bins['d'])/s:2.1%}
               E Tier (no relation):     {len(vid_bins['e'])/s:2.1%}
               """
        )
    )
    return vid_bins

# As of Feb 3, 2024, the LinearSVC Classifier performed as follows on the YouTube Holdout:
# ----------
# Of the 167 videos, their predicted tags break down as follows:
# S Tier (first tag match): 22.2%
# A Tier (tag match):       26.3%
# B Tier (ancestor match):  3.6%
# C Tier (any tag ancestor):13.2%
# D Tier (direct relative): 15.0%
# E Tier (no relation):     19.8%
#
# As of Oct 30, 2025:
# ----------
# Of the 255 videos, their predicted tags break down as follows:
# S Tier (first tag match): 30.6%
# A Tier (tag match):       21.6%
# B Tier (ancestor match):  3.1%
# C Tier (any tag ancestor):14.1%
# D Tier (direct relative): 11.4%
# E Tier (no relation):     19.2%
# 
# As of Sep, 14, 2026:
# ---------
# Of the 270 videos, their predicted tags break down as follows:
# S Tier (first tag match): 27.8%
# A Tier (tag match):       22.2%
# B Tier (ancestor match):  4.4%
# C Tier (any tag ancestor):14.8%
# D Tier (direct relative): 11.9%
# E Tier (no relation):     18.9%


if __name__ == "__main__":
    argument_parser = argparse.ArgumentParser(
        prog="python3 train_tag_predictor.py",
        description="Trains a mapping of doc strings to tag slugs.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    argument_parser.add_argument(
        'modelname',
        default="default",
        nargs='?',
        help="The file name to use when saving the model"
    )
    argument_parser.add_argument(
        '--exclude-youtube-data',
        dest='no_yt_data',
        action='store_true',
        help="Will use the YT Data as a test set instead of as a training set.",
    )
    argument_parser.add_argument(
        '--max-workers', '-w',
        dest='max_workers',
        type=int,
        default=4,
        help="Number of parallel workers for vectorizing and training node classifiers",
    )
    args = argument_parser.parse_args()
    data_sources: list[DataSource] = [WebsiteDataSource(), GoogleDriveFilesDataSource()]
    if not args.no_yt_data:
        data_sources.append(YouTubeDataSource())
    classifier = OBUTopicClassifier(
        data_sources=data_sources,
        max_workers=args.max_workers,
    )
    classifier.train()
    MODELS_DIRECTORY.mkdir(exist_ok=True)
    classifier.save_as(MODELS_DIRECTORY.joinpath(f"{args.modelname}.pkl"))
    print("Model file trained and saved!")
    if args.no_yt_data:
        predictor = TagPredictor(
            classifier.vectorizer_.vocabulary_,
            classifier.classifiers_,
        )
        report_model_score_against_youtube_data(predictor, gdrive_also=False)
