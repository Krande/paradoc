# 3D models from CAD files

A figure block in the markdown shows a STEP or IFC file. The web reader shows the model in 3D; Word, ODT, PDF
and HTML show a picture of it.

```markdown
<!-- paradoc:figure
figure_source: cad_model_file
figure_title: The bracket
source_inp: files/bracket.stp
camera_pos: iso_3
-->
```

- `source_inp`: the file, relative to the document's folder (the one that holds `00-main`).
- `camera_pos`: the view of the picture, `iso_3` if left out. Others are `iso_1`, `iso_2`, `iso_4`, `top`, `bottom`,
  `front`, `back`, `left`, `right`, and the ones set under `[cameras.custom.<name>]` in `paradoc.toml`.

paradoc has [ada-py](https://github.com/Krande/adapy) convert the file and draw the picture in every build.

## A ready-made model

Files of the same name beside the source are shown instead of a conversion:

| File | Use |
| --- | --- |
| `files/bracket.stp` | the source, named in the figure block |
| `files/bracket.glb` | the 3D model, shown as it is |
| `files/bracket.png` | the picture, shown as it is, whatever `camera_pos` says; optional |
| `files/bracket.glb.sha256` | the record of which source the two were made from |

Use this when documents are built without ada-py, when ada-py can't convert the source or converts it badly, or when
the conversion takes too long to repeat in every build. The `.glb` can come from any program.

### Record what it was made from

paradoc can't see from a `.glb` whether it was made from the source as it is now. Record that each time you have made
the `.glb` (and `.png`), in the document's folder:

```bash
paradoc record-glb files/bracket.stp
```

or in the Python script that makes them:

```python
from paradoc.figure_sources import write_model_record

write_model_record("files/bracket.stp")
```

This writes `files/bracket.glb.sha256`, with a checksum of each of the files. Commit it together with the source, the
`.glb` and the `.png`. Every build then compares the files with it. File times don't matter, nor do line ends that git
has changed in the source or the record.

The record says what you claim: run the command only if the `.glb` does show the source.

### Without a record

The model is shown, and the build warns that it `shows bracket.glb for bracket.stp without knowing whether it was
made from the file as it is now`. Check that it was, and record it.

### When the files don't match the record

The build fails with `bracket.glb may not show bracket.stp as it is now`, and the figure shows that error in the
output. The message names the files that have changed:

- **The source:** make the `.glb` and the `.png` again and record them. Or delete the `.glb` to have ada-py convert the
  source; the `.png` isn't used then either.
- **The `.glb`:** if you made it again from the source, only the record is missing. If not, make it again, or delete it.
- **Only the `.png`:** if it is a picture of the `.glb`, record it. If not, replace it, or delete it to have ada-py
  draw one.

A file that `is not in it` was added after the record was written, or the record is of another source, such as
`bracket.ifc` beside `bracket.stp`: both would use `bracket.glb`, so give one of them another name.

### Without a picture

If there is no `.png`, ada-py draws the picture from the `.glb`, seen from `camera_pos`. Where ada-py is missing or
can't draw (it needs a graphics driver), the build fails with `no picture of bracket.glb for this figure`, and the
figure shows the error in place of the picture and the model. Put a `bracket.png` beside the `.glb` and record again.
