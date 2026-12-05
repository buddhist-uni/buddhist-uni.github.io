import random
import socket
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest
from scipy.sparse import csr_matrix
from sklearn.feature_extraction.text import CountVectorizer

from parallel_count_vectorizer import ParallelCountVectorizer


def _assert_matches_sklearn(
    docs: list[str],
    *,
    lowercase: bool = False,
    stop_words: list[str] | None = None,
    min_df: int | float = 1,
    vocabulary: dict[str, int] | list[str] | None = None,
    dtype=np.int32,
    max_workers: int = 4,
    batch_bytes: int = 128,
    use_transform: bool = False,
):
    sk = CountVectorizer(
        lowercase=lowercase,
        stop_words=stop_words,
        min_df=min_df,
        vocabulary=vocabulary,
        dtype=dtype,
    )
    pv = ParallelCountVectorizer(
        lowercase=lowercase,
        stop_words=stop_words,
        min_df=min_df,
        vocabulary=vocabulary,
        dtype=dtype,
        max_workers=max_workers,
        batch_bytes=batch_bytes,
        min_parallel_bytes=0,
        show_progress=False,
    )

    if use_transform:
        assert vocabulary is not None
        X_sk = sk.transform(docs)
        X_pv = pv.transform(docs)
    else:
        X_sk = sk.fit_transform(docs)
        X_pv = pv.fit_transform(docs)

    assert isinstance(X_pv, csr_matrix)
    assert pv.vocabulary_ == sk.vocabulary_
    assert X_pv.shape == X_sk.shape
    assert X_pv.dtype == X_sk.dtype
    assert X_pv.has_sorted_indices

    # Ensure sklearn reference is also canonical/sorted before comparing raw arrays
    X_sk.sort_indices()
    X_sk.sum_duplicates()
    assert np.array_equal(X_pv.indptr, X_sk.indptr)
    assert np.array_equal(X_pv.indices, X_sk.indices)
    assert np.array_equal(X_pv.data, X_sk.data)


SAMPLE_NORMALIZED_DOCS = [
    "buddha dhamma sangha medit mindful insight",
    "medit mindful breath calm insight",
    "",
    "buddha dhamma sangha medit mindful insight",  # exact duplicate
    "karma rebirth ethics sila precept generos",
    "buddha teach four nobl truth eightfold path",
    "medit jhana samadhi breath calm",
    "a b c single letter token x y z medit",
    "",  # duplicate empty string
    "dhamma sangha vinaya monast precept",
    "buddha dhamma insight wisdom prajna",
    "karma ethics precept sila generos",
    "medit mindful breath calm insight",  # duplicate
]


@pytest.mark.parametrize("max_workers", [1, 2, 4])
@pytest.mark.parametrize("min_df", [1, 2, 3, 0.25])
def test_fit_transform_parity_normalized(max_workers, min_df):
    _assert_matches_sklearn(
        SAMPLE_NORMALIZED_DOCS,
        lowercase=False,
        stop_words=["breath", "calm", "nonexistent"],
        min_df=min_df,
        max_workers=max_workers,
        batch_bytes=64,
    )


@pytest.mark.parametrize("max_workers", [1, 4])
@pytest.mark.parametrize("lowercase", [False, True])
def test_fit_transform_parity_unicode_and_punctuation(max_workers, lowercase):
    docs = [
        "Pāli Dhamma & Saṃsāra: don't fear self-control!",
        "Śrāvakas, Bodhisattvas, café — hello_world 1234 x a",
        "Pāli Dhamma & Saṃsāra: don't fear self-control!",
        "Buddha's teachings on mindfulness (sati) and wisdom (paññā).",
        "simple ascii only text with spaces and underscore_word",
        "",
        "café mindfulness sati paññā dhamma",
    ]
    _assert_matches_sklearn(
        docs,
        lowercase=lowercase,
        stop_words=["and", "on"],
        min_df=1,
        max_workers=max_workers,
        batch_bytes=48,
    )


@pytest.mark.parametrize("max_workers", [1, 4])
def test_transform_with_fixed_vocabulary_parity(max_workers):
    vocab = {"buddha": 0, "dhamma": 1, "insight": 2, "medit": 3, "unseen_term": 4}
    _assert_matches_sklearn(
        SAMPLE_NORMALIZED_DOCS,
        lowercase=False,
        vocabulary=vocab,
        max_workers=max_workers,
        batch_bytes=64,
        use_transform=True,
    )
    # Also test fit_transform when fixed vocabulary is supplied
    _assert_matches_sklearn(
        SAMPLE_NORMALIZED_DOCS,
        lowercase=False,
        vocabulary=vocab,
        max_workers=max_workers,
        batch_bytes=64,
        use_transform=False,
    )


@pytest.mark.parametrize("max_workers", [1, 4])
def test_transform_with_list_vocabulary_parity(max_workers):
    vocab_list = ["buddha", "dhamma", "medit", "sangha"]
    _assert_matches_sklearn(
        SAMPLE_NORMALIZED_DOCS,
        lowercase=False,
        vocabulary=vocab_list,
        max_workers=max_workers,
        batch_bytes=64,
        use_transform=True,
    )


@pytest.mark.parametrize("max_workers", [1, 4])
def test_skewed_doc_sizes_larger_than_batch_bytes(max_workers):
    rng = random.Random(42)
    base_words = [f"stem{i}" for i in range(250)]
    docs = []
    # Mix tiny titles, empty strings, duplicates, and huge docs >> batch_bytes
    for i in range(60):
        if i % 10 == 0:
            docs.append(" ".join(rng.choices(base_words, k=2000)))
        elif i % 7 == 0:
            docs.append("")
        else:
            docs.append(" ".join(rng.choices(base_words, k=15)))
    # Add multi-tag duplicates
    docs.extend(docs[:20])

    _assert_matches_sklearn(
        docs,
        lowercase=False,
        stop_words=["stem0", "stem1", "stem2"],
        min_df=5,
        max_workers=max_workers,
        batch_bytes=512,
    )


def test_edge_cases_and_errors():
    pv = ParallelCountVectorizer(show_progress=False)
    with pytest.raises(ValueError, match="empty vocabulary"):
        pv.fit_transform([])

    with pytest.raises(ValueError, match="empty vocabulary"):
        pv.fit_transform(["", "   ", "a b"])

    pv_sw = ParallelCountVectorizer(stop_words=["only", "stop"], show_progress=False)
    with pytest.raises(ValueError, match="empty vocabulary"):
        pv_sw.fit_transform(["only stop", "stop only"])

    pv_high = ParallelCountVectorizer(min_df=10, show_progress=False)
    with pytest.raises(ValueError, match="After pruning"):
        pv_high.fit_transform(["buddha dhamma", "dhamma sangha"])

    pv_unfitted = ParallelCountVectorizer(show_progress=False)
    with pytest.raises(ValueError, match="Vocabulary"):
        pv_unfitted.transform(["buddha"])

    # Empty transform with fixed vocab
    pv_fixed = ParallelCountVectorizer(vocabulary={"buddha": 0, "dhamma": 1}, show_progress=False)
    X_empty = pv_fixed.transform([])
    assert X_empty.shape == (0, 2)
    assert X_empty.dtype == np.int32

    # Docs with zero vocabulary matches
    X_zeros = pv_fixed.transform(["unrelated words", ""])
    assert X_zeros.shape == (2, 2)
    assert X_zeros.nnz == 0


def test_parallel_works_with_global_socket_default_timeout():
    prev_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(30.0)
    try:
        docs = [f"buddha dhamma sangha doc{i} medit insight" for i in range(400)]
        _assert_matches_sklearn(
            docs,
            lowercase=False,
            stop_words=["insight"],
            min_df=2,
            max_workers=4,
            batch_bytes=256,
        )
    finally:
        socket.setdefaulttimeout(prev_timeout)


def test_datapoint_shares_combined_content_without_duplication(tmp_path):
    # Import train_tag_predictor's DataPoint/DataSource with mocked gdrive/tag_predictor
    saved = {}
    mock_modules = [
        "gdrive",
        "gdrive_base",
        "website",
        "pdfutils",
        "epubutils",
        "tag_predictor",
    ]
    for mod in mock_modules:
        if mod in sys.modules:
            saved[mod] = sys.modules[mod]

    try:
        mock_gdrive = MagicMock()
        mock_gdrive.FOLDERS_DATA.return_value = {}
        sys.modules["gdrive"] = mock_gdrive
        sys.modules["gdrive_base"] = MagicMock()
        sys.modules["website"] = MagicMock()
        sys.modules["pdfutils"] = MagicMock()
        sys.modules["epubutils"] = MagicMock()
        mock_tp = MagicMock()
        mock_tp.DATA_DIRECTORY = tmp_path
        mock_tp.STOP_WORDS = set()
        sys.modules["tag_predictor"] = mock_tp

        sys.modules.pop("train_tag_predictor", None)
        import train_tag_predictor as ttp

        dp = ttp.DataPoint(
            title_only="my title",
            full_training_text="body text my title my title",
            tag="t1",
        )
        assert dp.title_only == "my title"
        assert dp.full_training_text == "body text my title my title"

        ds = object.__new__(ttp.DataSource)
        ds.data = []
        ds.folders = {}
        ds.add_datapoints(
            title="buddha",
            content="long document text",
            tags=[("tag_a", 1), ("tag_b", 2), ("tag_c", 1)],
            normalize=False,
            title_weight=2,
        )
        assert len(ds.data) == 3
        expected = "long document text buddha buddha"
        assert all(dp.full_training_text == expected for dp in ds.data)
        assert ds.data[0].full_training_text is ds.data[1].full_training_text
        assert ds.data[1].full_training_text is ds.data[2].full_training_text

        ds.add_datapoints(
            title="only title",
            content="",
            tags=[("tag_a", 1)],
            normalize=False,
            title_weight=4,
        )
        assert ds.data[-1].title_only == "only title"
        assert ds.data[-1].full_training_text == ""

        ds.data[0].free_raw_text()
        assert ds.data[0].title_only is None
        assert ds.data[0].full_training_text is None
    finally:
        sys.modules.pop("train_tag_predictor", None)
        for mod in mock_modules:
            if mod in saved:
                sys.modules[mod] = saved[mod]
            else:
                sys.modules.pop(mod, None)
