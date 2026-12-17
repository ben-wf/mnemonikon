"""Fill gaps before automatic local enrollment without moving either live cursor."""
from __future__ import annotations

import argparse
from contextlib import closing
import fcntl
from pathlib import Path
import threading

from .embedding_follow import CONVERSATION_SQL, _publish, conversation_text
from .embedding_provider import resolve_provider
from .packed_archive import physical_messages
from .vector_store import VectorStore


def recover(store, provider, stop, *, batch_size=128):
    db = store.connection
    profile = store._current_chunk_profile()
    if not profile or (profile["provider"], profile["model_name"]) != (
        provider.provider_id, provider.model_id
    ):
        raise ValueError("Incompatible active index")
    identity = store._identity_from_profile(profile)
    boundary = db.execute("""SELECT value FROM metadata WHERE key IN
        ('lcm_local_embedding_since_chunk', 'lcm_local_e5_since_chunk')
        ORDER BY key='lcm_local_embedding_since_chunk' DESC LIMIT 1""").fetchone()
    if not boundary:
        raise ValueError("No automatic local enrollment")
    store.ensure_chunk_schema()
    end = int(boundary[0])
    table = physical_messages(db)
    last = processed = 0
    while not stop.is_set() and last < end:
        rows = db.execute(f"""SELECT store_id,content FROM {table}
            WHERE store_id>? AND store_id<=? AND {CONVERSATION_SQL} AND content IS NOT NULL
            ORDER BY store_id LIMIT ?""", (last, end, batch_size)).fetchall()
        if not rows:
            break
        sources = [(key, text) for key, text in rows if conversation_text(text)]
        if not _publish(store, provider, stop, sources, "chunk", identity):
            break
        last = rows[-1][0]
        processed += len(sources)
        yield processed


def main():
    from .local_embedding_runtime import LocalEmbeddingRuntime
    from .service import _settings
    from .unified import check_profile

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--qwen-home", type=Path, required=True)
    args = parser.parse_args()
    directory = args.directory.resolve()
    check_profile(directory)
    path = directory / "lcm.db"
    if not path.is_file():
        parser.error("Missing archive")
    config = _settings(qwen_home=args.qwen_home)
    stop = threading.Event()
    with Path(str(path) + ".conversation-recovery.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(VectorStore(path, config=config)) as store, closing(LocalEmbeddingRuntime(config)) as runtime:
            config._local_embedding_runtime = runtime
            provider = resolve_provider(config, for_backfill=True)
            processed = 0
            for processed in recover(store, provider, stop):
                print("Conversations checked:", processed, runtime.backend, flush=True)
            print("Finished:", processed, flush=True)


if __name__ == "__main__":
    main()
