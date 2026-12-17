"""Start the real service with a disposable profile for the Swift client tests."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import time

root = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("mnemonikon", root / "__init__.py")
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
from mnemonikon.local_client import LocalClient

if sys.argv[1] == "serve":
    from mnemonikon.service import main
    main()
    sys.exit()

with tempfile.TemporaryDirectory(prefix="mmk-ui-", dir="/tmp") as tmp:
    client = LocalClient(tmp, "sample")
    server = subprocess.Popen([sys.executable, "-ISB", __file__, "serve", "--profile", "sample", "--home", tmp],
                              env={"HOME": tmp})
    try:
        for _ in range(150):
            if server.poll() is not None:
                raise RuntimeError("Test service exited")
            try:
                client.request("status")
                break
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(.05)
        else:
            raise TimeoutError("Test service unavailable")
        records = [
            ("hermes", "user", "Wann treffen wir uns am Leuchtturm zum Zeichnen?"),
            ("hermes", "assistant", "Um acht an der Mole."),
            ("codex", "user", "Leuchtturm und Hafenkarten für das Skizzenbuch. " + "🌊e\u0301 " * 2200 + "Endmarke."),
            ("codex", "assistant", "Die Route führt am Nordhafen vorbei und dann über die alte Brücke zurück zur Stadt."),
        ]
        for index, (source, role, content) in enumerate(records):
            client.request("ingest", source=source, role=role, content=content, item_id=str(index),
                           thread_id="skizzenbuch-" + source, turn_id="1", timestamp="2026-03-12T09:15:00Z")
        for index in range(25):
            client.request("ingest", source="codex", role="user", content=f"Segelprobe {index}",
                           item_id=str(index), thread_id="logbuch", turn_id=str(index),
                           project="/tmp/Hafen", timestamp="2026-03-12T09:15:00Z")
        subprocess.run([sys.argv[1], tmp, *sys.argv[2:]], check=True, timeout=60)
    finally:
        server.terminate()
        server.wait(15)
