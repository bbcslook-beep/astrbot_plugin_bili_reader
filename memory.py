"""Bounded, scope-local transcript retrieval using the host's optional model services."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import sqlite3
import struct
import time
import unicodedata
from collections import Counter
from contextlib import closing
from pathlib import Path

from .host_compat import retrieval_providers
from .models import ReaderError, Transcript, VideoInfo
from .usage import usage_scope

_MAX_CHUNKS = 24
_MAX_CHARS = 480
_MAX_DIM = 4096
_MAX_PER_SCOPE = 200
_MAX_VIDEOS = 1000
_BATCH = 8
_CANDIDATES = 12
_SCHEMA = """
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS videos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL, key TEXT NOT NULL, bvid TEXT NOT NULL, page INTEGER NOT NULL,
        title TEXT NOT NULL, author TEXT NOT NULL, part_title TEXT NOT NULL, source TEXT NOT NULL,
        updated_at REAL NOT NULL, fingerprint TEXT NOT NULL, chunks INTEGER NOT NULL,
        profile TEXT NOT NULL, dim INTEGER NOT NULL, UNIQUE(scope, key)
    );
    CREATE INDEX IF NOT EXISTS by_scope ON videos(scope,updated_at DESC);
    CREATE INDEX IF NOT EXISTS by_age ON videos(updated_at DESC);
    CREATE TABLE IF NOT EXISTS impressions (
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        impression TEXT NOT NULL, topics TEXT NOT NULL, written_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS impression_budget (
        id INTEGER PRIMARY KEY CHECK(id=1), day INTEGER NOT NULL, spent INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS passages (
        video_id INTEGER REFERENCES videos(id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL, start REAL NOT NULL, end REAL NOT NULL,
        text TEXT NOT NULL, vector BLOB, PRIMARY KEY(video_id,ordinal)
    );
"""
_META = "key,bvid,page,title,author,part_title,source"
_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+")
_WORDS = re.compile(r"[^\W_]+")
_COMMON = set(
    "之前 以前 历史 看过 读过 上次 记得 记忆 回忆 分享 视频 里面 讲过 什么 怎么 提到 提过 说过".split()
)


def _scope(scope):
    if not isinstance(scope, str) or not scope.strip() or scope == "*" or len(scope) > 512:
        raise ValueError("请选择一个有效的记忆范围。")


def _key(key):
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        raise ValueError("视频标识无效。")


def _fingerprint(fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def _extract(info: VideoInfo, transcript: Transcript):
    if (
        not transcript.complete
        or not (
            transcript.source.startswith("subtitle")
            or transcript.source in {"asr", "stt", "astrbot_stt"}
        )
        or not re.fullmatch(r"BV[0-9a-zA-Z]{10}", info.bvid)
        or type(info.page) is not int
        or info.page < 1
        or type(info.cid) is not int
        or info.cid < 1
    ):
        raise ReaderError("memory_input", "只能索引有效分 P 的完整字幕或转写。")
    meta = (
        info.key,
        info.bvid,
        info.page,
        info.title[:256],
        info.author[:128],
        info.part_title[:160],
        transcript.source[:64],
    )
    passages = []
    for segment in transcript.segments:
        start, end = segment.start, segment.end
        if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start <= end:
            raise ReaderError("memory_time", "字幕时间异常，已跳过索引。")
        text = " ".join(segment.text.split())
        if not text:
            continue
        if passages:
            left, right, last = passages[-1]
            # Never invent precise timestamps for long STT clips, or merge across long silences.
            if (
                left <= start <= right + 8
                and end - left <= 75
                and len(last) + 1 + len(text) <= _MAX_CHARS
            ):
                passages[-1] = (left, max(end, right), f"{last} {text}")
                continue
        # Balance long speech clips, with a little overlap for terms crossing a split.
        pieces = max(1, math.ceil((len(text) - 16) / (_MAX_CHARS - 16)))
        width = math.ceil((len(text) + 16 * (pieces - 1)) / pieces)
        for n in range(pieces):
            i = n * (width - 16)
            passages.append((start, end, text[i : i + width]))
    if not passages:
        raise ReaderError("memory_empty", "没有可索引的字幕或转写。")
    if len(passages) > _MAX_CHUNKS:
        # Include both ends, sampling by passage count rather than just retaining the opening.
        step = (len(passages) - 1) / (_MAX_CHUNKS - 1)
        passages = [passages[round(i * step)] for i in range(_MAX_CHUNKS)]
    return meta, passages, _fingerprint((meta, passages))


def _document(row):
    return f"{row['title'][:100]} {row['part_title'][:60]} {row['author'][:40]}\n{row['text']}"


def _public(row):
    item = {name: row[name] for name in _META.split(",")}
    item["url"] = f"https://www.bilibili.com/video/{row['bvid']}?p={row['page']}"
    return item


def _unit(values, expected=0):
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= _MAX_DIM:
        raise ValueError("Invalid embedding")
    if expected and len(values) != expected:
        raise ValueError("Unexpected embedding dimension")
    if any(type(x) not in (float, int) or not math.isfinite(x) for x in values):
        raise ValueError("Non-numeric embedding")
    norm = math.hypot(*values)
    if not norm or not math.isfinite(norm):
        raise ValueError("Invalid embedding magnitude")
    return [x / norm for x in values]


def _fold(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _keywords(query):
    folded = _fold(query)
    chinese = set()
    for run in _HAN.findall(folded):
        if len(run) > 1:
            chinese.update(run[i : i + 2] for i in range(len(run) - 1))
        elif len(folded) == 1 or run not in "的了我你他这啥吗呢有在哪和与里是":
            chinese.add(run)
    words = set(_WORDS.findall(_HAN.sub(" ", folded)))
    return chinese - _COMMON if len(folded) > 2 else chinese, words


def _matches(text, chinese, words):
    text = _fold(text)
    hits = {term: text.count(term) for term in chinese if term in text}
    if words:
        hits.update(Counter(term for term in _WORDS.findall(_HAN.sub(" ", text)) if term in words))
    return hits, len(text)


def _retrieve(db, scope, query, profile, vector):
    """BM25 and cosine share no document statistics, embeddings or candidates across scopes."""
    chinese, words = _keywords(query)
    query_dim = len(vector)
    rows = db.execute(
        f"""SELECT {_META}, start,end,text,
           CASE WHEN profile=? AND dim=? THEN vector END AS vec
           FROM videos JOIN passages ON id=video_id
           WHERE scope=? ORDER BY updated_at DESC, id DESC, ordinal""",
        (profile, query_dim, scope),
    )
    documents, frequencies, lengths = [], [], []
    df, cosine = Counter(), {}
    compatible = 0
    for i, row in enumerate(rows):
        item = {**_public(row), "start": row["start"], "end": row["end"], "text": row["text"]}
        documents.append(item)
        hits, size = _matches(row["bvid"] + " " + _document(item), chinese, words)
        frequencies.append(hits)
        lengths.append(size)
        df.update(hits.keys())
        blob = row["vec"]
        if vector and isinstance(blob, bytes) and len(blob) == query_dim * 4:
            score = math.sumprod(struct.unpack(f"<{query_dim}f", blob), vector)
            if math.isfinite(score) and abs(score) <= 1.0001:
                compatible += 1
                if score >= 0.2:
                    cosine[i] = score
    count = len(documents)
    avg = sum(lengths) / count if count else 1
    idf = {word: math.log1p((count - freq + 0.5) / (freq + 0.5)) for word, freq in df.items()}
    bm25 = {}
    for i, matches in enumerate(frequencies):
        if matches:
            k = 1.2 * (0.25 + 0.75 * lengths[i] / avg)
            bm25[i] = sum(idf[word] * tf * 2.2 / (tf + k) for word, tf in matches.items())
    # Reciprocal rank fusion avoids comparing uncalibrated BM25 and cosine scales.
    fused = Counter()
    for ranks in (bm25, cosine):
        for rank, i in enumerate(sorted(ranks, key=ranks.get, reverse=True)[:60], 1):
            fused[i] += 1 / (60 + rank)
    mode = ("hybrid" if bm25 else "vector") if cosine else "lexical"
    # Keep space for other videos if many passages match just one title.
    hits, rest, used = [], [], Counter()
    for i, score in fused.most_common():
        item = {**documents[i], "score": round(score, 8)}
        key = item["key"]
        (hits if used[key] < 2 else rest).append(item)
        used[key] += 1
    return (hits + rest)[:_CANDIDATES], mode, compatible


def _ordered(results, items):
    if not isinstance(results, (tuple, list)) or not 0 < len(results) <= len(items):
        raise ValueError("Invalid rerank shape")
    scores = {}
    for result in results:
        index, score = result.index, result.relevance_score
        if (
            type(index) is not int
            or not 0 <= index < len(items)
            or index in scores
            or type(score) not in (int, float)
            or not math.isfinite(score)
        ):
            raise ValueError("Invalid rerank result")
        scores[index] = score
    return [{**items[i], "score": scores[i]} for i in sorted(scores, key=scores.get, reverse=True)]


class MemoryService:
    """Separate persistence and expiry from the interactive transcript cache."""

    def __init__(self, data_dir: Path, context, settings, logger, *, on_usage=None):
        self.path = Path(data_dir) / "memory.sqlite3"
        self.context, self.settings, self.logger = context, settings, logger
        self.on_usage = on_usage
        self._db_lock = asyncio.Lock()
        self._index_lock = asyncio.Lock()
        self._maintenance = asyncio.Lock()
        self._tasks = {}
        self._closed = False
        self._observed = {}
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)

    @property
    def busy(self):
        return bool(self._tasks or self._maintenance.locked() or self._db_lock.locked())

    def _enabled(self):
        settings = self.settings()
        if not settings.get("enabled", True) or not settings.get("memory_enabled"):
            raise ReaderError("memory_disabled", "请先启用长期记忆。")
        if self._closed or asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        return settings

    async def _run(self, scope, key, operation, *args):
        _scope(scope)
        if key is not None:
            _key(key)
        if self._closed or self._maintenance.locked() or len(self._tasks) >= 10:
            raise ReaderError("memory_busy", "记忆服务忙碌或已关闭。")
        self._enabled()
        task = asyncio.create_task(operation(scope, *args), name="bili-memory")
        self._tasks[task] = (scope, key)
        try:
            return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ReaderError("memory_cancelled", "记忆操作已取消。") from None
        finally:
            self._tasks.pop(task, None)

    async def _stop(self, scope=None, key=None):
        tasks = [
            task
            for task, (s, k) in self._tasks.items()
            if (scope is None or scope == s) and (not key or not k or k == key)
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            for task in tasks:
                self._tasks.pop(task, None)

    async def cancel_all(self):
        async with self._maintenance:
            await self._stop()

    async def close(self):
        self._closed = True
        await self.cancel_all()
        async with self._db_lock:
            pass

    async def _db(self, fn, *args):
        # Never call plugin settings (bound to the main-thread SQLite store) from a worker.
        cutoff = time.time() - self.settings().get("memory_days", 90) * 86400

        def run():
            with closing(sqlite3.connect(self.path, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA secure_delete=ON")
                with db:
                    db.execute("DELETE FROM videos WHERE updated_at < ?", (cutoff,))
                    return fn(db, *args)

        async with self._db_lock:
            if self._closed:
                raise ReaderError("memory_closed", "记忆服务已停止。")
            worker = asyncio.create_task(asyncio.to_thread(run))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # A thread cannot be forcibly cancelled. Drain it before a logout can erase rows.
                await asyncio.gather(worker, return_exceptions=True)
                raise
            except sqlite3.Error as exc:
                self.logger.warning("Memory database operation failed: %s", type(exc).__name__)
                raise ReaderError("memory_database", "记忆数据库暂时不可用。") from None

    def _provider(self, kind):
        selected = self.settings().get(kind + "_provider_id")
        if not selected:
            return None, "", 0
        try:
            for provider in retrieval_providers(self.context, kind):
                meta = provider.meta()
                if meta.id != selected:
                    continue
                dim = getattr(provider, "get_dim", lambda: 0)() if kind == "embedding" else 0
                if type(dim) is not int or not 0 <= dim <= _MAX_DIM:
                    raise ValueError("Invalid provider dimension")
                config = getattr(provider, "provider_config", {}) or {}
                stamp = _fingerprint(
                    (
                        selected,
                        getattr(meta, "type", ""),
                        getattr(meta, "model", ""),
                        getattr(provider, "model", ""),
                        dim,
                        config.get("embedding_model"),
                        config.get("embedding_api_base"),
                    )
                )
                return provider, stamp, dim
        except Exception as exc:
            self.logger.warning("Retrieval model unavailable: %s", type(exc).__name__)
        return None, "", 0

    def _active_profile(self):
        _, profile, dim = self._provider("embedding")
        return profile, dim or self._observed.get(profile, 0)

    async def _call(self, kind, function, *args, **kwargs):
        selected = self._enabled()[kind + "_provider_id"]
        if not selected:
            raise ReaderError("memory_model", "检索服务已变更。")
        started = time.monotonic()
        async with asyncio.timeout(8):
            result = await function(*args, **kwargs)
        if self.on_usage:
            try:
                self.on_usage(kind, selected, None, elapsed=time.monotonic() - started)
            except Exception as exc:
                self.logger.warning("Retrieval usage skipped: %s", type(exc).__name__)
        self._enabled()
        return result

    async def _embed(self, provider, doc, passages):
        model, profile, dim = provider
        if not model:
            return [], "向量服务不可用，已保留关键词索引。" if self.settings().get(
                "embedding_provider_id"
            ) else ""
        vectors = []
        try:
            with usage_scope(bvid=doc["bvid"], page=doc["page"], title=doc["title"]):
                for i in range(0, len(passages), _BATCH):
                    texts = [_document({**doc, "text": p[2]}) for p in passages[i : i + _BATCH]]
                    raw = await self._call("embedding", model.get_embeddings, texts)
                    if not isinstance(raw, (tuple, list)) or len(raw) != len(texts):
                        raise ValueError("Invalid embedding batch")
                    for values in raw:
                        vector = _unit(values, dim)
                        dim = len(vector)
                        vectors.append(struct.pack(f"<{dim}f", *vector))
        except Exception as exc:
            self.logger.warning("Memory embedding failed: %s", type(exc).__name__)
            return [], "向量生成失败，已保留关键词索引。请检查模型、维度和服务状态后补建。"
        self._observed[profile] = dim
        return vectors, ""

    @staticmethod
    def _save(db, scope, meta, fingerprint, passages, profile, vectors):
        now = time.time()
        # A provider change can re-embed the exact same material. Keep its
        # identity and journal entry, but drop a journal if the evidence changes.
        same = db.execute(
            "SELECT id FROM videos WHERE scope=? AND key=? AND fingerprint=?",
            (scope, meta[0], fingerprint),
        ).fetchone()
        if same:
            if vectors:
                MemoryService._replace_vectors(db, same["id"], profile, vectors)
            db.execute("UPDATE videos SET updated_at=? WHERE id=?", (now, same["id"]))
            return
        db.execute("DELETE FROM videos WHERE scope=? AND key=?", (scope, meta[0]))
        dim = len(vectors[0]) // 4 if vectors else 0
        row = db.execute(
            f"""INSERT INTO videos(scope,{_META},updated_at,fingerprint,chunks,profile,dim)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (scope, *meta, now, fingerprint, len(passages), profile if dim else "", dim),
        )
        db.executemany(
            "INSERT INTO passages VALUES(?,?,?,?,?,?)",
            [
                (row.lastrowid, n, *p, vectors[n] if vectors else None)
                for n, p in enumerate(passages)
            ],
        )
        db.execute(
            """DELETE FROM videos WHERE id IN (
            SELECT id FROM videos WHERE scope=? ORDER BY updated_at DESC,id DESC LIMIT -1 OFFSET ?)""",
            (scope, _MAX_PER_SCOPE),
        )
        db.execute(
            """DELETE FROM videos WHERE id IN (
            SELECT id FROM videos ORDER BY updated_at DESC,id DESC LIMIT -1 OFFSET ?)""",
            (_MAX_VIDEOS,),
        )

    async def remember(self, scope, info: VideoInfo, transcript: Transcript, notes=""):
        # Model summaries can contain visual descriptions and invented content. Only quote source text.
        return await self._run(scope, info.key, self._remember, info, transcript)

    async def _remember(self, scope, info, transcript):
        async with self._index_lock:
            self._enabled()
            meta, passages, fingerprint = await asyncio.to_thread(_extract, info, transcript)
            model = self._provider("embedding")
            profile = model[1]
            dim = model[2] or self._observed.get(profile, 0)
            previous = await self._db(
                lambda db: db.execute(
                    "SELECT id,profile,dim FROM videos WHERE scope=? AND key=? AND fingerprint=?",
                    (scope, info.key, fingerprint),
                ).fetchone()
            )
            result = {"key": info.key, "chunks": len(passages), "embedded": 0, "warning": ""}
            if previous and (
                not profile
                or (previous["profile"] == profile and (not dim or dim == previous["dim"]))
            ):
                await self._db(
                    lambda db: (
                        db.execute(
                            "UPDATE videos SET updated_at=? WHERE id=?",
                            (time.time(), previous["id"]),
                        ).rowcount
                    )
                )
                if profile:
                    result["embedded"] = len(passages)
                elif self.settings().get("embedding_provider_id"):
                    result["warning"] = "向量服务不可用，已保留关键词索引。"
                return result
            doc = dict(zip(_META.split(","), meta, strict=True))
            vectors, warning = await self._embed(model, doc, passages)
            self._enabled()
            if profile != self._active_profile()[0]:
                vectors, warning = [], "模型已切换，按关键词索引，可重新补建向量。"
            await self._db(self._save, scope, meta, fingerprint, passages, profile, vectors)
            return {**result, "embedded": len(vectors), "warning": warning}

    async def contains(self, scope, key):
        _scope(scope)
        _key(key)
        return await self._db(
            lambda db: (
                db.execute("SELECT 1 FROM videos WHERE scope=? AND key=?", (scope, key)).fetchone()
                is not None
            )
        )

    async def forget(self, scope=None, key=None):
        if scope is not None:
            _scope(scope)
        if key is not None:
            _key(key)
        async with self._maintenance:
            await self._stop(scope, key)
            count = await self._db(
                lambda db: (
                    db.execute(
                        "DELETE FROM videos WHERE (? IS NULL OR scope=?) AND (? IS NULL OR key=?)",
                        (scope, scope, key, key),
                    ).rowcount
                )
            )
            return {"deleted": count}

    async def journal_rows(self, scope, *, overview=False):
        """Return only live memories. Never read another scope's titles, tags or opinions."""
        _scope(scope)

        def listing(db):
            rows = db.execute(
                f"""SELECT {_META},updated_at,impression,topics,written_at
                    FROM videos LEFT JOIN impressions ON id=video_id
                    WHERE scope=? ORDER BY max(updated_at,coalesce(written_at,0)) DESC,id DESC""",
                (scope,),
            )
            items = [
                {
                    **_public(r),
                    "updated_at": r["updated_at"],
                    "impression": r["impression"] or "",
                    "topics": json.loads(r["topics"]) if r["topics"] else [],
                    "written_at": r["written_at"] or 0,
                }
                for r in rows
            ]
            if not overview:
                return items
            scopes = db.execute(
                "SELECT scope,count(*) AS videos FROM videos GROUP BY scope ORDER BY max(updated_at) DESC"
            )
            budget = db.execute(
                "SELECT spent FROM impression_budget WHERE day=?", (self._journal_day(),)
            ).fetchone()
            return items, [dict(r) for r in scopes], budget[0] if budget else 0

        return await self._db(listing)

    async def impression_material(self, scope, key, automatic):
        _scope(scope)
        _key(key)

        def read(db):
            row = db.execute(
                f"""SELECT id,{_META},video_id FROM videos LEFT JOIN impressions ON id=video_id
                    WHERE scope=? AND key=?""",
                (scope, key),
            ).fetchone()
            # An explicitly erased impression is a blank row. Never regenerate
            # or charge for it automatically on a repeat read.
            if not row or (automatic and row["video_id"] is not None):
                return None
            passages = db.execute(
                "SELECT start,text FROM passages WHERE video_id=? ORDER BY ordinal", (row["id"],)
            )
            return row["id"], _public(row), [dict(p) for p in passages]

        return await self._db(read)

    @staticmethod
    def _journal_day():
        return int((time.time() + 8 * 3600) // 86400)

    async def charge_impression(self, limit):
        # Count attempts (including failures) across all chats and reloads.
        day = self._journal_day()
        return await self._db(
            lambda db: (
                db.execute(
                    """INSERT INTO impression_budget VALUES(1,?,1) ON CONFLICT(id) DO UPDATE SET
                   spent=CASE WHEN day=excluded.day THEN spent+1 ELSE 1 END, day=excluded.day
                   WHERE day<>excluded.day OR spent<?""",
                    (day, limit),
                ).rowcount
            )
        )

    async def save_impression(self, scope, key, identity, impression="", topics=()):
        """Compare the exact video row before committing results of a slow model call."""
        _scope(scope)
        _key(key)
        return await self._db(
            lambda db: (
                db.execute(
                    """INSERT OR REPLACE INTO impressions(video_id,impression,topics,written_at)
                   SELECT id,?,?,? FROM videos WHERE scope=? AND key=? AND (? IS NULL OR id=?)""",
                    (
                        impression,
                        json.dumps(topics, ensure_ascii=False),
                        time.time() if impression else 0,
                        scope,
                        key,
                        identity,
                        identity,
                    ),
                ).rowcount
            )
        )

    async def stats(self, scope=None):
        if scope is not None:
            _scope(scope)
        profile, dim = self._active_profile()
        rows = await self._db(
            lambda db: [
                dict(row)
                for row in db.execute(
                    """SELECT scope,count(*) AS videos,sum(chunks) AS chunks,
               sum(CASE WHEN profile=? AND dim>0 AND (?=0 OR dim=?) THEN chunks ELSE 0 END) AS embedded
               FROM videos WHERE (? IS NULL OR scope=?) GROUP BY scope ORDER BY max(updated_at) DESC""",
                    (profile, dim, dim, scope, scope),
                )
            ]
        )
        counts = {name: sum(row[name] for row in rows) for name in ("videos", "chunks", "embedded")}
        return {**counts, "scopes": rows, "busy": self.busy}

    async def list_videos(self, scope, page=1, page_size=20):
        _scope(scope)
        if (
            type(page) is not int
            or not 1 <= page <= 10000
            or type(page_size) is not int
            or not 1 <= page_size <= 50
        ):
            raise ValueError("记忆页码或每页数量无效。")
        profile, dim = self._active_profile()

        def listing(db):
            total = db.execute("SELECT count(*) FROM videos WHERE scope=?", (scope,)).fetchone()[0]
            rows = db.execute(
                f"""SELECT {_META},updated_at,chunks,
                   CASE WHEN profile=? AND dim>0 AND (?=0 OR dim=?) THEN chunks ELSE 0 END AS embedded
                   FROM videos WHERE scope=? ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?""",
                (profile, dim, dim, scope, page_size, (page - 1) * page_size),
            )
            items = [{**dict(row), **_public(row)} for row in rows]
            return {"items": items, "page": page, "page_size": page_size, "total": total}

        return await self._db(listing)

    async def query(self, scope, query, limit=5):
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            raise ValueError("请输入 1 至 200 字的查询。")
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError("最多返回 10 个记忆片段。")
        return await self._run(scope, None, self._query, query.strip(), limit)

    async def _query(self, scope, query, limit):
        settings = self._enabled()
        stats = await self.stats(scope)
        if not stats["videos"]:
            return {"items": [], "mode": "lexical", "reranked": False, "warning": ""}
        warnings = []
        model, profile, dim = self._provider("embedding")
        vector = []
        if model and stats["embedded"]:
            try:
                vector = _unit(await self._call("embedding", model.get_embedding, query), dim)
                self._observed[profile] = len(vector)
            except Exception as exc:
                self.logger.warning("Memory query vector unavailable: %s", type(exc).__name__)
                warnings.append("查询向量生成失败，已使用关键词。")
        elif settings.get("embedding_provider_id"):
            warnings.append("当前模型暂无可用向量，已使用关键词。请检查服务并补建向量。")
        self._enabled()
        items, mode, compatible = await self._db(_retrieve, scope, query, profile, vector)
        if vector and compatible < stats["chunks"]:
            warnings.append("部分片段没有兼容向量，请补建向量。")
        reranked = False
        if settings.get("rerank_provider_id") and len(items) > 1:
            try:
                reranker = self._provider("rerank")[0]
                documents = [_document(item) for item in items]
                result = await self._call(
                    "rerank", reranker.rerank, query, documents, top_n=min(limit, len(items))
                )
                items = _ordered(result, items)
                reranked = True
            except Exception as exc:
                self.logger.warning("Memory rerank unavailable: %s", type(exc).__name__)
                warnings.append("重排序服务不可用，已保留原检索结果。")
        self._enabled()
        return {
            "items": items[:limit],
            "mode": mode,
            "reranked": reranked,
            "warning": "".join(warnings),
        }

    async def reindex(self, scope, key=None):
        return await self._run(scope, key, self._reindex, key)

    async def _reindex(self, scope, key):
        async with self._index_lock:
            self._enabled()
            provider = self._provider("embedding")
            model, profile, dim = provider
            if not model:
                raise ReaderError("memory_model", "请先选择可用的向量模型并保存。")
            dim = dim or self._observed.get(profile, 0)

            def pending(db):
                rows = db.execute(
                    f"""SELECT id,{_META} FROM videos WHERE scope=? AND
                       ((? IS NOT NULL AND key=?) OR
                        (? IS NULL AND (profile<>? OR (?<>0 AND dim<>?))))
                       ORDER BY updated_at DESC,id DESC LIMIT 5""",
                    (scope, key, key, key, profile, dim, dim),
                )
                return [
                    (
                        dict(row),
                        db.execute(
                            "SELECT start,end,text FROM passages WHERE video_id=? ORDER BY ordinal",
                            (row["id"],),
                        ).fetchall(),
                    )
                    for row in rows
                ]

            result = {"videos": 0, "chunks": 0, "embedded": 0, "warning": ""}
            for doc, passages in await self._db(pending):
                vectors, warning = await self._embed(provider, doc, passages)
                self._enabled()
                if not vectors or self._active_profile()[0] != profile:
                    result["warning"] = warning or "模型已切换，请重新补建向量。"
                    break
                if await self._db(self._replace_vectors, doc["id"], profile, vectors):
                    result["videos"] += 1
                    result["chunks"] += len(vectors)
                    result["embedded"] += len(vectors)
            return result

    @staticmethod
    def _replace_vectors(db, identity, profile, vectors):
        # Updating an index is not a new viewing and must not extend the retention period.
        changed = db.execute(
            "UPDATE videos SET profile=?,dim=? WHERE id=?",
            (profile, len(vectors[0]) // 4, identity),
        ).rowcount
        if changed:
            db.executemany(
                "UPDATE passages SET vector=? WHERE video_id=? AND ordinal=?",
                [(blob, identity, n) for n, blob in enumerate(vectors)],
            )
        return changed
