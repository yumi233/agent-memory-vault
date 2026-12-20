from __future__ import annotations

import argparse
import contextlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory_audit_autorun as autorun
import agent_memory_embedding_worker as worker
import agent_memory_index as memory_index
import agent_memory_search as search
import agent_memory_zvec_index as zvec


def _doc_markdown(title: str, summary: str, paragraphs: list[str], *, open_loop: str = "") -> str:
    body = "\n\n".join(paragraphs)
    loop_block = f"\n\n## 未闭环\n\n- {open_loop}\n" if open_loop else ""
    return (
        "---\n"
        "memory_type: project\n"
        "track: project\n"
        "project_id: oss-v22\n"
        "app_id: codex\n"
        "agent_scope: shared\n"
        "status: active\n"
        "temporal_policy: reviewable\n"
        "verified_at: 2026-12-10\n"
        "review_after_days: 90\n"
        "---\n\n"
        f"# {title}\n\n"
        f"## 当前有效摘要\n\n{summary}\n\n"
        f"## 详情\n\n{body}{loop_block}\n"
    )


class FakeVectorStore:
    def __init__(self, dim: int = 3) -> None:
        self.embedding_dim = dim
        self.vectors: dict[str, list[float]] = {}
        self.fields: dict[str, dict[str, object]] = {}
        self.opened = False
        self.closed = False

    def open_existing(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.closed = True

    def fetch_embeddings(self, chunk_ids: list[str]) -> dict[str, list[float]]:
        return {cid: list(self.vectors[cid]) for cid in chunk_ids if cid in self.vectors}

    def replace_chunks(
        self,
        chunks: list[zvec.Chunk],
        embeddings: list[list[float]],
        old_chunk_ids: list[str],
    ) -> None:
        for cid in old_chunk_ids:
            self.vectors.pop(cid, None)
            self.fields.pop(cid, None)
        for chunk, emb in zip(chunks, embeddings, strict=True):
            self.vectors[chunk.chunk_id] = list(emb)
            self.fields[chunk.chunk_id] = {"path": str(chunk.path), "chunk_index": chunk.chunk_index}


class OssV22OptimizationTests(unittest.TestCase):
    def test_default_doctor_timeout_is_300_seconds(self) -> None:
        self.assertEqual(autorun.DEFAULT_DOCTOR_TIMEOUT, 300)
        with mock.patch.object(sys, "argv", ["agent_memory_audit_autorun.py"]):
            parsed = autorun.parse_args()
        self.assertEqual(parsed.doctor_timeout, 300)

    def test_incremental_scan_skips_unchanged_and_catches_backdated_same_size_edit(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            vault = Path(raw_root).resolve() / "vault"
            (vault / "项目").mkdir(parents=True)
            doc_a = vault / "项目" / "alpha.md"
            doc_b = vault / "项目" / "beta.md"
            doc_c = vault / "项目" / "gamma.md"
            doc_a.write_text(_doc_markdown("Alpha", "Alpha summary", ["Paragraph one."]), encoding="utf-8")
            doc_b.write_text(_doc_markdown("Beta", "Beta token AAA111", ["Body token BBB222."], open_loop="todo-1"), encoding="utf-8")
            doc_c.write_text(_doc_markdown("Gamma", "Gamma summary", ["To be deleted."], open_loop="todo-2"), encoding="utf-8")

            db_path = Path(raw_root).resolve() / "state.sqlite"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                with mock.patch.object(memory_index, "VAULT_ROOT", vault):
                    memory_index.init_db(conn)
                    memory_index.scan(conn)
                    conn.commit()

                    with mock.patch.object(memory_index, "load_doc", wraps=memory_index.load_doc) as wrapped_load:
                        memory_index.scan(conn)
                        conn.commit()
                    self.assertEqual(wrapped_load.call_count, 0)

                    # Same-size edit with backdated mtime must still be re-indexed, and deleted doc_c purged.
                    orig_stat = doc_b.stat()
                    old_text = doc_b.read_text(encoding="utf-8")
                    new_text = old_text.replace("AAA111", "ZZZ999").replace("todo-1", "todo-9")
                    self.assertEqual(len(old_text.encode("utf-8")), len(new_text.encode("utf-8")))
                    doc_b.write_text(new_text, encoding="utf-8")
                    os.utime(doc_b, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
                    doc_c.unlink()

                    with mock.patch.object(memory_index, "load_doc", wraps=memory_index.load_doc) as wrapped_load2:
                        memory_index.scan(conn)
                        conn.commit()
                    self.assertEqual(wrapped_load2.call_count, 1)

                    paths = {str(r[0]) for r in conn.execute("SELECT rel_path FROM memory_docs")}
                    self.assertEqual(paths, {"项目/alpha.md", "项目/beta.md"})
                    for fts_table in ("memory_fts", "memory_fts_unicode", "memory_fts_trigram"):
                        fts_paths = {str(r[0]) for r in conn.execute(f"SELECT rel_path FROM {fts_table}")}
                        self.assertEqual(fts_paths, {"项目/alpha.md", "项目/beta.md"})
                    hits = conn.execute(
                        "SELECT rel_path FROM memory_fts_unicode WHERE memory_fts_unicode MATCH '\"ZZZ999\"'"
                    ).fetchall()
                    self.assertEqual([str(r[0]) for r in hits], ["项目/beta.md"])
                    loops = [str(r[0]) for r in conn.execute("SELECT item FROM memory_open_loops ORDER BY item")]
                    self.assertEqual(loops, ["todo-9"])

    def test_zvec_chunk_reuse_embeds_only_changed_chunks_and_lazy_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            vault = Path(raw_root).resolve() / "vault"
            (vault / "项目").mkdir(parents=True)
            note = vault / "项目" / "long.md"
            p1 = "First long section about architecture. " * 25
            p2 = "Second long section about consensus and leases. " * 25
            p3 = "Third long section about hybrid retrieval ranking. " * 25
            note.write_text(_doc_markdown("Long Doc", "Stable summary", [p1, p2, p3]), encoding="utf-8")

            db_path = Path(raw_root).resolve() / "state.sqlite"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                with mock.patch.object(memory_index, "VAULT_ROOT", vault):
                    memory_index.init_db(conn)
                    memory_index.scan(conn)
                    zvec.init_db(conn)
                    docs = zvec.load_index_docs(conn, vault)
                    self.assertEqual(len(docs), 1)

                    store = FakeVectorStore(dim=3)
                    embedded_batches: list[list[str]] = []
                    embedder = mock.Mock()

                    def fake_embed_docs(texts: list[str]) -> list[list[float]]:
                        embedded_batches.append(list(texts))
                        return [[0.1 * (i + 1), 0.2, 0.3] for i in range(len(texts))]

                    embedder.embed_documents.side_effect = fake_embed_docs
                    embedder.embed_query.return_value = [0.1, 0.2, 0.3]

                    status, count, detail = zvec.refresh_doc(
                        memory_index, conn, store, embedder, docs[0], "binding-v1", 3, False
                    )
                    conn.commit()
                    self.assertEqual((status, detail), ("indexed", ""))
                    self.assertGreaterEqual(count, 3)
                    initial_chunk_total = len(embedded_batches[0])
                    self.assertEqual(initial_chunk_total, count)

                    # Append a 4th section without altering summary, p1, p2, or p3.
                    p4 = "Fourth brand new section added in incremental note. " * 25
                    note.write_text(_doc_markdown("Long Doc", "Stable summary", [p1, p2, p3, p4]), encoding="utf-8")
                    memory_index.scan(conn)
                    docs2 = zvec.load_index_docs(conn, vault)
                    embedded_batches.clear()
                    status2, count2, detail2 = zvec.refresh_doc(
                        memory_index, conn, store, embedder, docs2[0], "binding-v1", 3, False
                    )
                    conn.commit()
                    self.assertEqual((status2, detail2), ("indexed", ""))
                    self.assertGreater(count2, count)
                    # Unchanged chunks (summary + p1 + p2 + p3) are reused from store; only new chunk(s) embedded.
                    self.assertEqual(len(embedded_batches), 1)
                    self.assertEqual(len(embedded_batches[0]), count2 - count)
                    self.assertEqual(len(store.vectors), count2)

                    # Unchanged run_indexing does not trigger embed_query preflight at all.
                    embedder.embed_query.reset_mock()
                    scan_args = argparse.Namespace(
                        scan=True,
                        prune=False,
                        changed_file=[],
                        model="fake",
                        model_revision="a" * 40,
                        model_manifest="missing.json",
                        embedding_dim=3,
                        device="cpu",
                        cache_folder="",
                        require_local_model=False,
                        force=False,
                        json=True,
                        _embedding_binding={"binding_id": "binding-v1"},
                    )
                    with (
                        mock.patch.object(zvec, "EmbeddingGemmaEmbedder", return_value=embedder),
                        contextlib.redirect_stdout(contextlib.ExitStack()),
                    ):
                        import io
                        buf = io.StringIO()
                        with contextlib.redirect_stdout(buf):
                            rc = zvec.run_indexing(scan_args, memory_index, conn, store)
                    self.assertEqual(rc, 0)
                    embedder.embed_query.assert_not_called()

    def test_inprocess_zvec_search_fast_path_and_close_order(self) -> None:
        events: list[str] = []

        @contextlib.contextmanager
        def fake_lock(*, exclusive: bool, timeout: float):
            self.assertTrue(exclusive)
            events.append("lock")
            try:
                yield
            finally:
                events.append("unlock")

        fake_store = mock.Mock()
        fake_store.open_existing.side_effect = lambda: events.append("open")
        fake_store.search.side_effect = lambda _emb, _lim: (events.append("search") or [("cid1", 0.15)])
        fake_store.close.side_effect = lambda: events.append("close")

        args = argparse.Namespace(
            no_zvec=False,
            semantic_mode="auto",
            query="hybrid speed",
            limit=5,
            zvec_timeout=5.0,
            zvec_lock_timeout=2.0,
            worker_cold_timeout=8.0,
            worker_warm_timeout=2.0,
            worker_idle_seconds=600,
            zvec_max_distance=0.72,
            candidate_pool_min=64,
            candidate_pool_factor=16,
            candidate_pool_scope_min=128,
            candidate_pool_max=512,
            track="",
            memory_type="",
            project_id="",
            current_project="",
            user_id="",
            agent_id="",
            agent_scope="",
            app_id="",
            session_id="",
            status="",
            has_open_loop=False,
            as_of="2026-12-11",
        )
        fake_conn = mock.MagicMock()
        with (
            mock.patch.object(search, "ZVEC_PYTHON", sys.executable),
            mock.patch.object(search, "ZVEC_SCRIPT", search.SCRIPT_ROOT / "agent_memory_zvec_index.py"),
            mock.patch("importlib.util.find_spec", return_value=object()),
            mock.patch.object(zvec, "assert_runtime_ready", return_value={"ready": True}),
            mock.patch.object(worker, "resolve_model_binding", return_value=("a" * 40, "b" * 64)),
            mock.patch.object(worker, "model_binding_id", return_value="c" * 64),
            mock.patch.object(search, "secure_sqlite_connect", return_value=fake_conn),
            mock.patch.object(zvec, "assert_schema_ready"),
            mock.patch.object(zvec, "assert_index_binding"),
            mock.patch.object(
                worker,
                "embed_query",
                return_value=([0.1, 0.2, 0.3], {"worker_status": "ok", "worker_restart_count": 0}),
            ) as mock_embed_query,
            mock.patch.object(zvec, "ZvecStore", return_value=fake_store),
            mock.patch.object(zvec, "zvec_lock", side_effect=fake_lock),
            mock.patch.object(
                zvec,
                "vector_rows",
                return_value=[
                    {
                        "path": "/vault/项目/a.md",
                        "rel_path": "项目/a.md",
                        "title": "A",
                        "memory_id": "d" * 64,
                        "raw_distance": 0.15,
                        "summary": "fast hit",
                        "memory_type": "project",
                        "track": "project",
                        "project_id": "p1",
                        "verified_at": "2026-12-10",
                    }
                ],
            ),
            mock.patch.object(search, "connect", return_value=contextlib.nullcontext(object())),
            mock.patch.object(search, "enrich_from_db", side_effect=lambda r, _c: r),
            mock.patch.object(search, "annotate_temporal_from_db", side_effect=lambda r, _c, _d: r),
            mock.patch.dict(os.environ, {"AGENT_MEMORY_EMBEDDING_WORKER_SOCKET": "/tmp/custom-bench.sock"}),
        ):
            results, warnings = search.zvec_search(args)

        self.assertEqual(warnings, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].rel_path, "项目/a.md")
        self.assertEqual(getattr(args, "_zvec_status"), "ok")
        self.assertEqual(events, ["lock", "open", "search", "close", "unlock"])
        self.assertEqual(mock_embed_query.call_args.kwargs["socket_base"], Path("/tmp/custom-bench.sock").resolve())

    def test_run_search_verifies_runtime_ready_once_across_parallel_backends(self) -> None:
        args = argparse.Namespace(
            query="single ready check",
            limit=5,
            ranking_version="hybrid-v2",
            _shadow_benchmark_bypass=True,
            no_zvec=False,
            semantic_mode="auto",
            no_log=True,
            force_rg=False,
            zvec_timeout=5.0,
            zvec_lock_timeout=2.0,
            worker_cold_timeout=8.0,
            worker_warm_timeout=2.0,
            worker_idle_seconds=600,
            zvec_max_distance=0.72,
            candidate_pool_min=64,
            candidate_pool_factor=16,
            candidate_pool_scope_min=128,
            candidate_pool_max=512,
            rg_timeout=5,
            track="",
            memory_type="",
            project_id="",
            current_project="",
            cross_project=False,
            as_of="2026-12-11",
            user_id="",
            agent_id="",
            agent_scope="",
            app_id="",
            session_id="",
            status="",
            has_open_loop=False,
            include_inactive=False,
            include_supporting=False,
            include_superseded=False,
        )
        with (
            mock.patch.dict(os.environ, {"MEMORY_ACTOR": "codex"}),
            mock.patch.object(search, "assert_runtime_ready", return_value={"ready": True}) as mock_ready,
            mock.patch.object(zvec, "assert_runtime_ready", return_value={"ready": True}) as mock_zvec_ready,
            mock.patch.object(search, "sqlite_search", side_effect=lambda _a: (search.connect(read_only=True), [])[1] or ([], [])),
            mock.patch.object(search, "secure_sqlite_connect", return_value=mock.MagicMock()),
            mock.patch.object(search, "zvec_search", return_value=([], [])),
            mock.patch.object(search, "index_projection_health", side_effect=lambda: (search.connect(read_only=True) and {"status": "ok"})),
        ):
            search.run_search(args)
        self.assertEqual(mock_ready.call_count, 1)
        self.assertEqual(mock_zvec_ready.call_count, 0)


if __name__ == "__main__":
    unittest.main()
