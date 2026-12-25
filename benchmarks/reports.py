"""Made-up reports of a stated size, built in code with a fixed seed."""

import shutil
import struct
import zlib

import numpy as np
import pandas as pd

WORDS = "alpha beta gamma delta load case result stress model check value limit section".split()


def _png(pixels: np.ndarray) -> bytes:
    h, w, _ = pixels.shape
    raw = b"".join(b"\0" + row.tobytes() for row in pixels)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    head = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def make_report(root, n_files: int, rows: int = 20):
    """A report folder: ``n_files`` markdown files, each with 4 sections of 120 words, a formula, a ``rows`` x 5 table
    from the database and a picture. No plots: they need a browser."""
    from paradoc import OneDoc
    from paradoc.db import dataframe_to_table_data

    g = np.random.default_rng(1)
    main = root / "00-main"
    (main / "img").mkdir(parents=True)
    (main / "img/a.png").write_bytes(_png(g.integers(0, 255, (300, 400, 3), dtype=np.uint8)))
    for i in range(n_files):
        text = [f"# Chapter {i}\n"]
        for j in range(4):
            text.append(f"## Part {i}.{j}\n\n{' '.join(g.choice(WORDS, 120))}. See [@tbl:t{i}].\n")
        text.append(f"$$ a_{{{i}}} = b^2 + c $$ {{#eq:e{i}}}\n\n${{ t{i} }}\n\n![Image {i}](img/a.png){{#fig:i{i}}}\n")
        (main / f"{i:04d}-sec.md").write_text("\n".join(text))
    seed = root.parent / f"{root.name}-db"
    one = OneDoc(root, work_dir=seed)
    for i in range(n_files):
        df = pd.DataFrame(g.normal(size=(rows, 5)), columns=list("abcde"))
        one.db_manager.add_table(dataframe_to_table_data(key=f"t{i}", df=df, caption=f"Table {i}"))
    one.db_manager.close()
    shutil.copy(seed / "data.db", root / "data.db")
    return root
