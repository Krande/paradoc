# Paradoc

[![Anaconda-Server Badge](https://anaconda.org/conda-forge/paradoc/badges/version.svg)](https://anaconda.org/conda-forge/paradoc)
[![Anaconda-Server Badge](https://anaconda.org/conda-forge/paradoc/badges/latest_release_date.svg)](https://anaconda.org/conda-forge/paradoc)
[![Anaconda-Server Badge](https://anaconda.org/conda-forge/paradoc/badges/platforms.svg)](https://anaconda.org/conda-forge/paradoc)
[![Anaconda-Server Badge](https://anaconda.org/conda-forge/paradoc/badges/downloads.svg)](https://anaconda.org/conda-forge/paradoc)

A python library for parametric documentation based on markdown and pandoc. `paradoc` brings
some additional functionality to ensure improved end-formatting for .docx exports and integrating 
variable substitution. Use `{{__variable__}}` in your markdown files to insert any text prior to running pandoc.

Install using

```
mamba install paradoc
```

_(Note! Exporting to PDF with LaTeX needs a LaTeX engine. [Tectonic](https://tectonic-typesetting.github.io/) is on
conda-forge for Windows, Linux and macOS, and downloads the TeX files a document needs the first time it needs them)_

```
mamba install paradoc tectonic
```

An installed `xelatex` (MiKTeX, TeX Live) is used before Tectonic; `PARADOC_PDF_ENGINE` picks the engine explicitly.

OpenDocument (`.odt`) export needs nothing beyond pandoc: `one.compile(name, export_format="odt")`.


Note! This is a very experimental project so expect things to break.

## Usage

Paradoc by default assumes you have a folder structure set up as this;

```mermaid
graph LR
    . --> 00-main/
    . --> 01-app/
```

whereas `00-main` and `01-app` contains markdown (.md) files representing content in your
main and appendix respectively. Both `00-main` and `01-app` can contain as many subdirectories
as you prefer. The document order is simply the alphabetical order of subdirectories and naming of markdown files.

Figures, tables and equations are numbered per top-level heading, and the counter restarts at
each new one: "Figure 6.3" is the third figure under heading 6. In the appendix the chapter part
is the appendix letter: "Figure A.2", "Table B.1". Captions and cross-references use the same
numbers in the web reader, the HTML, the DOCX, the ODT and the PDF. Headings are numbered 1, 1.1,
1.1.1 in the main part and A, A.1, A.1.1 in the appendix ("Appendix A" on a top-level appendix
heading) in the web reader, the DOCX, the ODT and the PDF (a document whose metadata sets
`numbersections: false` keeps an unnumbered PDF). For one running count of figures and tables
instead, pass
`OneDoc(..., chapter_numbering=False)` or set `chapter_numbering = false` under `[paradoc]` in
`paradoc.toml`.

A figure can show a STEP or IFC file, in 3D in the web reader. [docs/3d_models.md](docs/3d_models.md) describes the
figure block, and how to use a ready-made `.glb` and record which source it was made from (`paradoc record-glb`).

### Cli usage

Make sure you activate the conda environment you installed `paradoc` in. Then run

```bash
paradoc build . --name my-doc --auto-open
```

`paradoc build <doc_dir>` runs the document's task DAG (`tasks.py`) and compiles the document to the
outputs listed in its `paradoc.toml`. `--name` sets the output file stem (default: the directory name),
`--work-dir` where the build is written (default: `temp/<doc>`), and `--profile` picks a
`[build.<profile>]` table. `--auto-open` opens the result when the build is done.
`--no-compile` runs only the task DAG, and `--bind-filters` additionally binds the filters
(it has no effect without `--no-compile`).

The work directory belongs to one source directory at a time. When another document is built in it (the
default is named after the source folder alone), paradoc first deletes what it wrote there itself: `_build`,
`_dist`, `.paradoc_cache` and `data.db` (one you put there yourself is kept as `data.db.old`). Copy finished
outputs out of `_dist`, or give each document its own `--work-dir`, to keep them.

A build that lost content still writes every output, then lists what is missing and exits with status 1
(`OneDoc.compile()` and `OneDoc.export_static()` raise `BuildFailed`). What fails a build:

- a figure block or plot that fails: a visible `[paradoc build error]` placeholder stands where it would be;
- a `${ name }` or `{{name}}` that resolves to nothing: it stays in the output as written. In formulas, code,
  comments and raw LaTeX these are plain text and do not fail; elsewhere, put it in backticks or write `\${name}`;
- a function given to `add_equation` that cannot be printed as formulas, because it holds an `if`, a loop, `+=`, a
  tuple assignment or a call such as `print()`, or has only a `return`. The same placeholder stands in its place, and
  the error names the file and line. Such a function was printed in parts before. Pass `custom_eq_str_compiler=...`,
  a function that returns the markdown, to write the formulas yourself. `return`, `import`, `assert`, `pass` and
  docstrings are left out without an error;
- a `filters.py` that raises when it is loaded;
- a local image that an output cannot show. Remote images (`https:`, `data:`) are not checked. An HTML
  `<img src="...">` is a picture in every format, with its `alt`, `width` and `height`; one without `src` fails;
- a web bundle, or a part of it, that cannot be written; in `export_static` also a 3D model that the document
  shows and that is not found.

Other commands: `paradoc dev <doc_dir>` (build the web page, serve it on this computer and live-reload; `--also docx`
builds that format too, `--host 0.0.0.0` opens the page to the network), `paradoc publish <doc_dir>`
(compile and upload to a running `paradoc-serve`), `paradoc record-glb <source>` (see
[3D models](docs/3d_models.md)).

`paradoc-serve` takes files of up to 200 MB each. `PARADOC_MAX_UPLOAD_MB` in its environment changes that, and
`paradoc publish` checks every file against it before it sends the first. A proxy in front of the server can have a
lower limit of its own.

A publish goes live in one step, when all its files have arrived; until then readers get the version before, which
stays for another 24 hours. A document published this way doesn't open on an older server: to go back to one, publish
it again with the older `paradoc publish`. [More on this](deploy/helm/paradoc-frontend/README.md#uploads).

The `paradoc-serve` container image (`ghcr.io/krande/paradoc`) runs as uid and gid 10001. A folder mounted at
`/data/bundle` must be readable for that user, and writable for uploads (`chown -R 10001:10001 <folder>`); the Helm
chart in `deploy/helm` takes care of that. `docker run --user 0:0` runs it as root, as before.

The older single-shot compile, without the task DAG, is the `paradoc` command inside the `paradoc`
group (hence the repeated name):

```bash
paradoc paradoc paradoc . my-doc --export-format html --auto-open
```

Use `paradoc --help` and `paradoc <command> --help` to see all available options.

### Usage as a python module

This is for more advanced users who want to integrate paradoc into their own build system.

#### Convert to a single Word DOCX

```python
# build.py
from paradoc import OneDoc

one = OneDoc()
one.compile("MyDocument.docx")
```

_(this is pretty much what the cli does under the hood)_

#### Performing variable substitution

Assuming you have somewhere in any of your documents a variable `{{__val_gM__}}` the following
example will substitute that variable with the number 1.15.

```python
# build.py
from paradoc import OneDoc

one = OneDoc()
one.variables["val_gM"] = 1.15
one.compile("MyDocument.docx")
```

## For developers

For developers interested in contributing to this project feel free to 
make a fork, experiment and create a pull request when you have something you 
would like to add/change/remove. 

Before making a pull request you need to lint with, isort, flake8 and black.
Assuming you have a cmd terminal open in the repo directory you can
run

````
pip install black isort flake8
isort .
flake8 .
black .
````

## Project Responsible ###

	Kristoffer H. Andersen
