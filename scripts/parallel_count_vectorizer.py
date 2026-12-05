#!/bin/python3
"""Memory-bounded parallel Map-Reduce CountVectorizer drop-in for training.

Designed for large pre-normalized text corpora (such as extracted PDFs/EPUBs)
where scikit-learn's single-threaded CountVectorizer is both CPU-bound and
memory-heavy (because it builds a full unpruned vocabulary + matrix before
pruning by `min_df`).

Architecture
------------
1. Deduplicate identical documents (weighted by multiplicity) without copying
   string contents.
2. Pass 1 (Map-Reduce DF counting):
   - Spawns lightweight worker subprocesses (`~25 MB` RSS each, importing only
     stdlib + `numpy` — never re-importing the caller's `__main__` script or
     copying parent text memory).
   - Streams small batches over per-worker UNIX `socketpair` connections using
     strict request-response backpressure (bounded IPC RAM, zero deadlock risk,
     dynamic load balancing across skewed document sizes).
   - Workers return their merged local DF dict once upon completion and exit so
     100% of Pass 1 worker RAM is returned to the OS before Pass 2 begins.
   - Parent merges worker DF dicts one at a time, filters `stop_words`,
     single-character tokens, and `df < min_df`, sorts surviving terms
     lexicographically, and releases the raw DF dict.
3. Pass 2 (Map-Reduce CSR construction):
   - Fresh lightweight workers receive only the pruned `vocabulary_` and stream
     batches of unique documents to emit compact `int32` CSR chunks.
   - Parent assembles chunks directly into one `scipy.sparse.csr_matrix`, sorts
     column indices in-place in C++, and expands deduplicated rows back to the
     original document order.
"""

from __future__ import annotations

from array import array
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from multiprocessing.connection import Connection, wait as wait_conns
import numbers
import os
import re
import socket
import subprocess
import sys
import traceback
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from scipy.sparse import csr_matrix

# If a document contains only ASCII word characters and ASCII whitespace,
# `doc.split()` (filtering `len >= 2`) is mathematically identical to sklearn's
# default `(?u)\b\w\w+\b` regex, while running ~3x faster in C.
_NON_SIMPLE_RE = re.compile(r"[^a-zA-Z0-9_ \t\n\r]")
_SKLEARN_TOKEN_RE = re.compile(r"(?u)\b\w\w+\b")


def _tokenize_unique(doc: str, lowercase: bool) -> set[str]:
    """Return the set of tokens in `doc` (for Pass 1 DF counting).

    In the ASCII fast path this may include 1-character tokens; those are
    stripped once when finalizing the global DF table after Pass 1.
    """
    if lowercase:
        doc = doc.lower()
    if _NON_SIMPLE_RE.search(doc) is None:
        return set(doc.split())
    return set(_SKLEARN_TOKEN_RE.findall(doc))


def _tokenize_list(doc: str, lowercase: bool) -> list[str]:
    """Return list of tokens in `doc` (for Pass 2 CSR)."""
    if lowercase:
        doc = doc.lower()
    if _NON_SIMPLE_RE.search(doc) is None:
        return doc.split()
    return _SKLEARN_TOKEN_RE.findall(doc)


def _iter_batches(
    docs: Sequence[str],
    weights: Sequence[int] | None,
    batch_bytes: int,
    max_docs_per_batch: int = 512,
):
    """Yield `(batch_id, batch_payload)` slices capped by byte size and doc count."""
    batch_id = 0
    batch: list[Any] = []
    cur_bytes = 0
    n = len(docs)
    for i in range(n):
        doc = docs[i]
        doc_len = len(doc)
        if batch and (cur_bytes + doc_len > batch_bytes or len(batch) >= max_docs_per_batch):
            yield batch_id, batch
            batch_id += 1
            batch = []
            cur_bytes = 0
        if weights is not None:
            batch.append((doc, weights[i]))
        else:
            batch.append(doc)
        cur_bytes += doc_len
    if batch:
        yield batch_id, batch


def _vectorize_batch(
    batch_docs: Sequence[str],
    vocab: dict[str, int],
    lowercase: bool,
    dtype: np.dtype,
    idx_typecode: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Convert a batch of documents into compact `(row_nnz, indices, data)` arrays.

    Column indices within each row are sorted later in-place in C++ via
    `csr_matrix.sort_indices()`, avoiding per-token Python loops and tuple sorting.
    """
    vocab_get = vocab.get
    row_nnz = np.empty(len(batch_docs), dtype=np.int32)
    indices = array(idx_typecode)
    data_typecode = "i" if dtype == np.int32 else "q"
    data = array(data_typecode)
    ind_extend = indices.extend
    dat_extend = data.extend

    for i, doc in enumerate(batch_docs):
        if not doc:
            row_nnz[i] = 0
            continue
        counts = Counter(map(vocab_get, _tokenize_list(doc, lowercase)))
        counts.pop(None, None)
        nnz = len(counts)
        row_nnz[i] = nnz
        if nnz:
            ind_extend(counts.keys())
            dat_extend(counts.values())

    idx_dtype = np.int32 if idx_typecode == "i" else np.int64
    return (
        row_nnz,
        np.array(indices, dtype=idx_dtype),
        np.array(data, dtype=dtype),
    )


def _run_pass1_worker(conn: Connection) -> None:
    """Subprocess entrypoint for Pass 1: accumulate weighted document frequencies."""
    try:
        lowercase: bool = conn.recv()
        df: Counter[str] = Counter()
        df_update = df.update
        df_get = df.get
        while True:
            batch = conn.recv()
            if batch is None:
                break
            for doc, weight in batch:
                if not doc:
                    continue
                tokens = _tokenize_unique(doc, lowercase)
                if weight == 1:
                    df_update(tokens)
                else:
                    for tok in tokens:
                        df[tok] = df_get(tok, 0) + weight
            conn.send(("done", len(batch)))
        conn.send(("result", dict(df)))
    except Exception:
        try:
            conn.send(("error", traceback.format_exc()))
        except Exception:
            pass
    finally:
        conn.close()


def _run_pass2_worker(conn: Connection) -> None:
    """Subprocess entrypoint for Pass 2: vectorize batches against pruned vocab."""
    try:
        vocab, lowercase, dtype, idx_typecode = conn.recv()
        while True:
            item = conn.recv()
            if item is None:
                break
            batch_id, batch_docs = item
            row_nnz, indices, data = _vectorize_batch(
                batch_docs, vocab, lowercase, dtype, idx_typecode
            )
            conn.send(("chunk", batch_id, row_nnz, indices, data))
    except Exception:
        try:
            conn.send(("error", traceback.format_exc()))
        except Exception:
            pass
    finally:
        conn.close()


def _spawn_workers(mode: str, count: int) -> list[tuple[subprocess.Popen, Connection]]:
    """Launch `count` lightweight worker subprocesses connected via UNIX socketpairs."""
    workers: list[tuple[subprocess.Popen, Connection]] = []
    script_path = os.path.abspath(__file__)
    try:
        for _ in range(count):
            parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            # Clear O_NONBLOCK in case socket.setdefaulttimeout() was set globally
            # (e.g. by httplib2/gdrive), since Connection expects blocking fds.
            parent_sock.setblocking(True)
            child_sock.setblocking(True)
            child_fd = child_sock.fileno()
            try:
                proc = subprocess.Popen(
                    [sys.executable, script_path, mode, str(child_fd)],
                    pass_fds=(child_fd,),
                    close_fds=True,
                )
            except BaseException:
                parent_sock.close()
                child_sock.close()
                raise
            child_sock.close()
            conn = Connection(parent_sock.detach())
            workers.append((proc, conn))
    except BaseException:
        _shutdown_workers(workers, had_error=True)
        raise
    return workers


def _shutdown_workers(
    workers: list[tuple[subprocess.Popen, Connection]],
    had_error: bool,
) -> None:
    """Cleanly close connections and reap/terminate worker subprocesses."""
    for proc, conn in workers:
        try:
            conn.close()
        except Exception:
            pass
        if had_error and proc.poll() is None:
            proc.terminate()
    for proc, _ in workers:
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class ParallelCountVectorizer:
    """Memory-bounded parallel drop-in for sklearn's CountVectorizer.

    Supports the feature subset needed by training pipelines:
    `lowercase`, `stop_words`, `min_df`, `vocabulary`, and `dtype`.
    Produces vocabulary dicts and CSR matrices identical to
    `sklearn.feature_extraction.text.CountVectorizer`.
    """

    def __init__(
        self,
        *,
        lowercase: bool = False,
        stop_words: Iterable[str] | None = None,
        min_df: int | float = 1,
        vocabulary: Mapping[str, int] | Iterable[str] | None = None,
        dtype: Any = np.int32,
        max_workers: int | None = None,
        batch_bytes: int = 4 * 1024 * 1024,
        min_parallel_bytes: int = 512 * 1024,
        show_progress: bool = True,
    ) -> None:
        self.lowercase = lowercase
        self.stop_words = frozenset(stop_words) if stop_words is not None else frozenset()
        self.min_df = min_df
        self.vocabulary = vocabulary
        self.dtype = np.dtype(dtype)
        self.max_workers = max(1, max_workers if max_workers is not None else (os.cpu_count() or 1))
        self.batch_bytes = max(1, int(batch_bytes))
        self.min_parallel_bytes = max(0, int(min_parallel_bytes))
        self.show_progress = show_progress

        if vocabulary is not None:
            self.vocabulary_ = self._normalize_vocabulary(vocabulary)

    @staticmethod
    def _normalize_vocabulary(vocabulary: Mapping[str, int] | Iterable[str]) -> dict[str, int]:
        if isinstance(vocabulary, Mapping):
            return {str(k): int(v) for k, v in vocabulary.items()}
        vocab: dict[str, int] = {}
        for i, term in enumerate(vocabulary):
            if term in vocab:
                raise ValueError(f"Vocabulary contains repeated term: {term!r}")
            vocab[str(term)] = i
        return vocab

    @staticmethod
    def _deduplicate(raw_documents: Sequence[str]) -> tuple[list[str], list[int], np.ndarray, int]:
        """Deduplicate documents by value without copying string contents."""
        n_docs = len(raw_documents)
        doc_to_uid: dict[str, int] = {}
        unique_docs: list[str] = []
        unique_weights: list[int] = []
        row_to_uid = np.empty(n_docs, dtype=np.int32)
        total_chars = 0

        for i, doc in enumerate(raw_documents):
            uid = doc_to_uid.get(doc)
            if uid is None:
                uid = len(unique_docs)
                doc_to_uid[doc] = uid
                unique_docs.append(doc)
                unique_weights.append(1)
                total_chars += len(doc)
            else:
                unique_weights[uid] += 1
            row_to_uid[i] = uid

        del doc_to_uid
        return unique_docs, unique_weights, row_to_uid, total_chars

    def _effective_workers(self, n_unique: int, total_chars: int) -> int:
        if self.max_workers <= 1 or n_unique < 2 or total_chars < self.min_parallel_bytes:
            return 1
        return min(self.max_workers, n_unique)

    def _effective_batch_bytes(self, total_chars: int, workers: int) -> int:
        if workers <= 1:
            return self.batch_bytes
        return min(self.batch_bytes, max(256 * 1024, total_chars // (workers * 8)))

    def _pass1_count_df(
        self,
        unique_docs: list[str],
        unique_weights: list[int],
        n_docs: int,
        workers: int,
        batch_bytes: int,
    ) -> dict[str, int]:
        """Pass 1: compute global document frequencies and build pruned vocabulary."""
        n_unique = len(unique_docs)
        if workers == 1:
            df: Counter[str] = Counter()
            df_update = df.update
            df_get = df.get
            iterator: Iterable[tuple[str, int]] = zip(unique_docs, unique_weights)
            if self.show_progress:
                from tqdm import tqdm

                iterator = tqdm(iterator, total=n_unique, desc="Pass 1/2 (vocab)")
            for doc, weight in iterator:
                if not doc:
                    continue
                tokens = _tokenize_unique(doc, self.lowercase)
                if weight == 1:
                    df_update(tokens)
                else:
                    for tok in tokens:
                        df[tok] = df_get(tok, 0) + weight
            raw_df = dict(df)
            del df
        else:
            raw_df = self._pass1_parallel(unique_docs, unique_weights, workers, batch_bytes)

        # Remove stop words and 1-character tokens (matching sklearn's `(?u)\b\w\w+\b`)
        stop_words = self.stop_words
        if stop_words:
            for sw in stop_words:
                raw_df.pop(sw, None)
        for tok in [t for t in raw_df if len(t) < 2]:
            del raw_df[tok]

        if not raw_df:
            raise ValueError(
                "empty vocabulary; perhaps the documents only contain stop words"
            )

        min_doc_count = (
            self.min_df
            if isinstance(self.min_df, numbers.Integral)
            else self.min_df * n_docs
        )
        kept_terms = sorted(term for term, count in raw_df.items() if count >= min_doc_count)
        del raw_df

        if not kept_terms:
            raise ValueError(
                "After pruning, no terms remain. Try a lower min_df or a higher max_df."
            )

        vocab = {term: idx for idx, term in enumerate(kept_terms)}
        del kept_terms
        return vocab

    def _pass1_parallel(
        self,
        unique_docs: list[str],
        unique_weights: list[int],
        workers: int,
        batch_bytes: int,
    ) -> dict[str, int]:
        worker_pool = _spawn_workers("--pass1", workers)
        had_error = False
        pbar = None
        if self.show_progress:
            from tqdm import tqdm

            pbar = tqdm(total=len(unique_docs), desc=f"Pass 1/2 (vocab)")

        try:
            batch_iter = _iter_batches(unique_docs, unique_weights, batch_bytes)
            busy_conns: set[Connection] = set()
            used_conns: list[Connection] = []

            # Send configuration and first batch to each worker (strict request-response)
            for _, conn in worker_pool:
                conn.send(self.lowercase)
                try:
                    _, batch = next(batch_iter)
                except StopIteration:
                    conn.send(None)
                else:
                    conn.send(batch)
                    busy_conns.add(conn)
                    used_conns.append(conn)

            # Drain responses and feed each idle worker immediately
            while busy_conns:
                ready = wait_conns(list(busy_conns))
                for conn in ready:
                    assert isinstance(conn, Connection)
                    try:
                        msg = conn.recv()
                    except EOFError as exc:
                        raise RuntimeError("Pass 1 worker exited unexpectedly") from exc
                    if msg[0] == "error":
                        raise RuntimeError(f"Pass 1 worker failed:\n{msg[1]}")
                    if pbar is not None:
                        pbar.update(msg[1])
                    try:
                        _, next_batch = next(batch_iter)
                    except StopIteration:
                        conn.send(None)
                        busy_conns.remove(conn)
                    else:
                        conn.send(next_batch)

            # Collect & merge worker DF dicts one at a time to keep peak RAM low
            total_df: dict[str, int] = {}
            total_get = total_df.get
            for _, conn in worker_pool:
                try:
                    msg = conn.recv()
                except EOFError as exc:
                    raise RuntimeError("Pass 1 worker exited before sending DF result") from exc
                if msg[0] == "error":
                    raise RuntimeError(f"Pass 1 worker failed:\n{msg[1]}")
                worker_df: dict[str, int] = msg[1]
                if not total_df:
                    total_df = worker_df
                    total_get = total_df.get
                else:
                    for tok, cnt in worker_df.items():
                        total_df[tok] = total_get(tok, 0) + cnt
                del worker_df, msg
            return total_df
        except BaseException:
            had_error = True
            raise
        finally:
            if pbar is not None:
                pbar.close()
            _shutdown_workers(worker_pool, had_error)

    def _pass2_build_csr(
        self,
        unique_docs: list[str],
        vocab: dict[str, int],
        workers: int,
        batch_bytes: int,
    ) -> csr_matrix:
        """Pass 2: vectorize unique documents into a canonical CSR matrix."""
        from scipy.sparse import csr_matrix

        n_unique = len(unique_docs)
        n_cols = (max(vocab.values()) + 1) if vocab else 0
        if n_unique == 0 or n_cols == 0:
            return csr_matrix((n_unique, n_cols), dtype=self.dtype)

        idx_typecode = "i" if n_cols <= np.iinfo(np.int32).max else "q"

        if workers == 1:
            chunks: list[tuple[np.ndarray, np.ndarray, np.ndarray] | None] = []
            pbar = None
            if self.show_progress:
                from tqdm import tqdm

                pbar = tqdm(total=n_unique, desc="Pass 2/2 (matrix)")
            try:
                for _, batch_docs in _iter_batches(unique_docs, None, batch_bytes):
                    chunks.append(
                        _vectorize_batch(
                            batch_docs, vocab, self.lowercase, self.dtype, idx_typecode
                        )
                    )
                    if pbar is not None:
                        pbar.update(len(batch_docs))
            finally:
                if pbar is not None:
                    pbar.close()
        else:
            chunks = self._pass2_parallel(unique_docs, vocab, workers, idx_typecode, batch_bytes)

        # Assemble chunks directly into one CSR matrix, releasing chunks progressively.
        total_nnz = sum(len(c[1]) for c in chunks if c is not None)
        idx_dtype = (
            np.int32
            if (total_nnz <= np.iinfo(np.int32).max and n_cols <= np.iinfo(np.int32).max)
            else np.int64
        )
        indptr = np.empty(n_unique + 1, dtype=idx_dtype)
        indptr[0] = 0
        indices = np.empty(total_nnz, dtype=idx_dtype)
        data = np.empty(total_nnz, dtype=self.dtype)

        row_offset = 0
        nnz_offset = 0
        for b_idx in range(len(chunks)):
            chunk = chunks[b_idx]
            chunks[b_idx] = None
            assert chunk is not None
            row_nnz, b_indices, b_data = chunk
            n_rows = len(row_nnz)
            b_nnz = len(b_indices)
            if n_rows:
                np.cumsum(
                    row_nnz,
                    dtype=idx_dtype,
                    out=indptr[row_offset + 1 : row_offset + 1 + n_rows],
                )
                indptr[row_offset + 1 : row_offset + 1 + n_rows] += nnz_offset
                row_offset += n_rows
            if b_nnz:
                indices[nnz_offset : nnz_offset + b_nnz] = b_indices
                data[nnz_offset : nnz_offset + b_nnz] = b_data
                nnz_offset += b_nnz
            del row_nnz, b_indices, b_data, chunk

        del chunks
        X = csr_matrix((data, indices, indptr), shape=(n_unique, n_cols), copy=False)
        X.sort_indices()
        X._has_canonical_format = True
        return X

    def _pass2_parallel(
        self,
        unique_docs: list[str],
        vocab: dict[str, int],
        workers: int,
        idx_typecode: str,
        batch_bytes: int,
    ) -> list[tuple[np.ndarray, np.ndarray, np.ndarray] | None]:
        worker_pool = _spawn_workers("--pass2", workers)
        had_error = False
        pbar = None
        if self.show_progress:
            from tqdm import tqdm

            pbar = tqdm(total=len(unique_docs), desc=f"Pass 2/2 (matrix)")

        try:
            batch_iter = _iter_batches(unique_docs, None, batch_bytes)
            busy_conns: set[Connection] = set()
            chunks_by_id: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
            num_batches = 0

            config = (vocab, self.lowercase, self.dtype, idx_typecode)
            for _, conn in worker_pool:
                conn.send(config)
                try:
                    batch_id, batch_docs = next(batch_iter)
                except StopIteration:
                    conn.send(None)
                else:
                    conn.send((batch_id, batch_docs))
                    num_batches += 1
                    busy_conns.add(conn)

            while busy_conns:
                ready = wait_conns(list(busy_conns))
                for conn in ready:
                    assert isinstance(conn, Connection)
                    try:
                        msg = conn.recv()
                    except EOFError as exc:
                        raise RuntimeError("Pass 2 worker exited unexpectedly") from exc
                    if msg[0] == "error":
                        raise RuntimeError(f"Pass 2 worker failed:\n{msg[1]}")
                    _, batch_id, row_nnz, indices, data = msg
                    chunks_by_id[batch_id] = (row_nnz, indices, data)
                    if pbar is not None:
                        pbar.update(len(row_nnz))
                    try:
                        next_id, next_docs = next(batch_iter)
                    except StopIteration:
                        conn.send(None)
                        busy_conns.remove(conn)
                    else:
                        conn.send((next_id, next_docs))
                        num_batches += 1

            return [chunks_by_id.pop(i) for i in range(num_batches)]
        except BaseException:
            had_error = True
            raise
        finally:
            if pbar is not None:
                pbar.close()
            _shutdown_workers(worker_pool, had_error)

    def fit_transform(self, raw_documents: Sequence[str]) -> csr_matrix:
        """Learn vocabulary (unless fixed) and return document-term CSR matrix."""
        if self.vocabulary is not None:
            self.vocabulary_ = self._normalize_vocabulary(self.vocabulary)
            return self.transform(raw_documents)

        n_docs = len(raw_documents)
        if n_docs == 0:
            raise ValueError(
                "empty vocabulary; perhaps the documents only contain stop words"
            )

        unique_docs, unique_weights, row_to_uid, total_chars = self._deduplicate(raw_documents)
        workers = self._effective_workers(len(unique_docs), total_chars)
        batch_bytes = self._effective_batch_bytes(total_chars, workers)

        vocab = self._pass1_count_df(unique_docs, unique_weights, n_docs, workers, batch_bytes)
        self.vocabulary_ = vocab
        del unique_weights
        from executils import reclaim_memory

        reclaim_memory()

        unique_csr = self._pass2_build_csr(unique_docs, vocab, workers, batch_bytes)
        del unique_docs

        if unique_csr.shape[0] == n_docs:
            del row_to_uid
            return unique_csr

        X = unique_csr[row_to_uid]
        del unique_csr, row_to_uid
        return X

    def transform(self, raw_documents: Sequence[str]) -> csr_matrix:
        """Transform documents into a document-term CSR matrix using `vocabulary_`."""
        if not hasattr(self, "vocabulary_"):
            raise ValueError("Vocabulary wasn't fitted or provided.")

        vocab = self.vocabulary_
        n_docs = len(raw_documents)
        n_cols = (max(vocab.values()) + 1) if vocab else 0
        if n_docs == 0 or n_cols == 0:
            from scipy.sparse import csr_matrix

            return csr_matrix((n_docs, n_cols), dtype=self.dtype)

        unique_docs, _, row_to_uid, total_chars = self._deduplicate(raw_documents)
        workers = self._effective_workers(len(unique_docs), total_chars)
        batch_bytes = self._effective_batch_bytes(total_chars, workers)

        unique_csr = self._pass2_build_csr(unique_docs, vocab, workers, batch_bytes)
        del unique_docs

        if unique_csr.shape[0] == n_docs:
            del row_to_uid
            return unique_csr

        X = unique_csr[row_to_uid]
        del unique_csr, row_to_uid
        return X


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("--pass1", "--pass2"):
        raise SystemExit("Usage: parallel_count_vectorizer.py (--pass1|--pass2) <socket_fd>")
    _fd = int(sys.argv[2])
    os.set_blocking(_fd, True)
    _conn = Connection(_fd)
    if sys.argv[1] == "--pass1":
        _run_pass1_worker(_conn)
    else:
        _run_pass2_worker(_conn)
