# CHANGELOG


## v0.14.4 (2026-12-26)

### Bug Fixes

- A build no longer prints data of another source directory or of an earlier build
  ([#68](https://github.com/Krande/paradoc/pull/68),
  [`e21d8cc`](https://github.com/Krande/paradoc/commit/e21d8ccee4c6fd38da03d32909fc133d7f72259d))

- **serve**: Draw only safe HTML from documents, and limit admin rights of API tokens
  ([#83](https://github.com/Krande/paradoc/pull/83),
  [`977b5e9`](https://github.com/Krande/paradoc/commit/977b5e9e91fca46b4bcd84ec3e54e4b56839ef5e))

- **tasks**: No crash when a cache key covers certain classes
  ([#89](https://github.com/Krande/paradoc/pull/89),
  [`a77ea82`](https://github.com/Krande/paradoc/commit/a77ea821da572ef5a3d8de36420840ff4096a383))

### Chores

- Remove the benchmarks folder ([#88](https://github.com/Krande/paradoc/pull/88),
  [`a9a16a1`](https://github.com/Krande/paradoc/commit/a9a16a1d0935c959957b8f7c21cab2d17602d4bc))


## v0.14.3 (2026-12-25)

### Bug Fixes

- A web export prepares the document once, and a repeated build no longer reuses the previous one's
  tables and figures ([#62](https://github.com/Krande/paradoc/pull/62),
  [`6cfab56`](https://github.com/Krande/paradoc/commit/6cfab569238eb4542fdb9f04a91bc8fab9ea1049))

- **docx**: Export reports of many files faster ([#87](https://github.com/Krande/paradoc/pull/87),
  [`72fd5f2`](https://github.com/Krande/paradoc/commit/72fd5f2467ec30f0ef90ffe543ca44cead6ee1b3))

- **docx**: Number tables and figures by their label, not their caption text
  ([#67](https://github.com/Krande/paradoc/pull/67),
  [`6f6cc6d`](https://github.com/Krande/paradoc/commit/6f6cc6d0bd8f1ce27bb5d840fb4773b1a9680fe3))

- **docx**: Number the first sub-headings of an appendix A.1, not Appendix A
  ([#77](https://github.com/Krande/paradoc/pull/77),
  [`fd2f222`](https://github.com/Krande/paradoc/commit/fd2f222b85ade4a8dee8f37db22a74011a0d984b))

- **export**: Show each markdown file its own image in ODT and LaTeX PDF, in every image form
  ([#78](https://github.com/Krande/paradoc/pull/78),
  [`1607a3f`](https://github.com/Krande/paradoc/commit/1607a3fe780fcad7c4ef45ef2962e1bc038c34bf))

- **export**: Show each markdown file its own image when two use the same path
  ([#66](https://github.com/Krande/paradoc/pull/66),
  [`157f5b5`](https://github.com/Krande/paradoc/commit/157f5b581ffe1ebc19ca990e17b772ae88c41551))

- **figures**: Print the current picture of a changed image or plot
  ([#65](https://github.com/Krande/paradoc/pull/65),
  [`4668665`](https://github.com/Krande/paradoc/commit/4668665a9ccfdaa56eebc5483e9117af4e382128))

- **frontend**: Keep the row order of any table, show footnotes, and draw documents without a level
  1 heading ([#75](https://github.com/Krande/paradoc/pull/75),
  [`d582ccd`](https://github.com/Krande/paradoc/commit/d582ccd3bbcd89c546ea1e71f3d93b46bd38f5f3))

- **pdf**: Name the PDF engine and its error on the first line of a failed export
  ([#59](https://github.com/Krande/paradoc/pull/59),
  [`651c4a9`](https://github.com/Krande/paradoc/commit/651c4a9bd7f6156e6c1657859b056019fa77a87c))

- **serve**: Answer other requests during a 3D download, and never serve plots of a replaced
  document ([#74](https://github.com/Krande/paradoc/pull/74),
  [`43ebf6d`](https://github.com/Krande/paradoc/commit/43ebf6d0c309b7922edafb76392cf466007c7f1e))

- **serve**: Bring a project id in the address to one form
  ([#76](https://github.com/Krande/paradoc/pull/76),
  [`e545693`](https://github.com/Krande/paradoc/commit/e545693a87b6bf2d8a1a3c64263abdcc6906bb22))

- **serve**: Close archived projects under their id, and keep private files out of shared caches
  ([#72](https://github.com/Krande/paradoc/pull/72),
  [`77a6afa`](https://github.com/Krande/paradoc/commit/77a6afaef0f7981e60c664d791547179391a8371))

- **serve**: List and serve a bundle that has no database
  ([#73](https://github.com/Krande/paradoc/pull/73),
  [`5dbf2ed`](https://github.com/Krande/paradoc/commit/5dbf2ed792510a3a21e9001b56c789b3ce142f57))

- **substitution**: Replace every {{name}} on a line, at its own position, and leave code alone
  ([#70](https://github.com/Krande/paradoc/pull/70),
  [`05804bc`](https://github.com/Krande/paradoc/commit/05804bc1f2caa81e752ba069459fab50f8a5eb8a))

- **tables**: Give a repeated table or plot a label that nothing else in the document has
  ([#84](https://github.com/Krande/paradoc/pull/84),
  [`a0214ff`](https://github.com/Krande/paradoc/commit/a0214ffa69776c5cef583ae60737863c43e7aebb))

- **tables**: Keep bools and row order of tables stored in the database
  ([#63](https://github.com/Krande/paradoc/pull/63),
  [`d92d57f`](https://github.com/Krande/paradoc/commit/d92d57f9bf5dfb674655d4e99c794831049d049e))

- **tasks**: A changed constant or helper value no longer gives a stale cache hit
  ([#64](https://github.com/Krande/paradoc/pull/64),
  [`6aebc51`](https://github.com/Krande/paradoc/commit/6aebc51e55a962ab60267f64138c584ee4d6a24d))

- **web**: Show the text before the first heading, whole outline titles and every image
  ([#69](https://github.com/Krande/paradoc/pull/69),
  [`355807f`](https://github.com/Krande/paradoc/commit/355807fc0c14c65116093ca2afc5f9f031170844))

### Chores

- Bump prefix-dev/setup-pixi from 0.11.3 to 0.11.4 in the dependencies group
  ([#58](https://github.com/Krande/paradoc/pull/58),
  [`26af97f`](https://github.com/Krande/paradoc/commit/26af97ff9aa77db745b109913cab6e7bf80802a4))

- **ci**: Make PDFs with Tectonic on Windows and cache its TeX files
  ([#61](https://github.com/Krande/paradoc/pull/61),
  [`c74a461`](https://github.com/Krande/paradoc/commit/c74a4612cb87e9b1805b7c8ee04d6d5f4a3fed60))

- **ci**: Run the server and frontend tests, and fail when their dependencies are missing
  ([#71](https://github.com/Krande/paradoc/pull/71),
  [`43e2f18`](https://github.com/Krande/paradoc/commit/43e2f182395d3e1cc76d5c551bb3df8386c5eb4b))

- **ci**: Skip the package name lookup in the conda package check
  ([#81](https://github.com/Krande/paradoc/pull/81),
  [`7303020`](https://github.com/Krande/paradoc/commit/730302086cf47e0f6b04a1320681d09219da7499))

- **deps**: Pin Playwright to 1.66.1 ([#60](https://github.com/Krande/paradoc/pull/60),
  [`205ba15`](https://github.com/Krande/paradoc/commit/205ba151f17b8466c2b76c86adb8e7617e75013b))

- **tests**: Check the content of exported documents
  ([#80](https://github.com/Krande/paradoc/pull/80),
  [`abe2010`](https://github.com/Krande/paradoc/commit/abe2010817c661e8b2917e68ed270af1a2211822))

- **tests**: Cover how the server's routes are registered
  ([#79](https://github.com/Krande/paradoc/pull/79),
  [`4800087`](https://github.com/Krande/paradoc/commit/48000877e16e6773a58c82309c0f854f44a16dd8))


## v0.14.2 (2026-12-19)

### Bug Fixes

- Run pr-review on pull_request and tag-on-merge on push, deputy v0.13.0
  ([#56](https://github.com/Krande/paradoc/pull/56),
  [`eebca36`](https://github.com/Krande/paradoc/commit/eebca365ba1a2009b1f44b1ee99b1461311c7d2f))

- Visible placeholder and failing build for a broken block, working figure cameras, compile leaves
  the source tree alone ([#55](https://github.com/Krande/paradoc/pull/55),
  [`0bdd290`](https://github.com/Krande/paradoc/commit/0bdd290bc2d3055630637feebd67d787369ea952))

### Chores

- Bump Krande/deputy from 0.10.0 to 0.12.0 in the dependencies group
  ([#54](https://github.com/Krande/paradoc/pull/54),
  [`f307a71`](https://github.com/Krande/paradoc/commit/f307a71b2356eae60a8fa78db8ffa9c88fc7ef9a))

- **tests**: Remove redundant tests and share the expensive example builds
  ([#57](https://github.com/Krande/paradoc/pull/57),
  [`d5e97e8`](https://github.com/Krande/paradoc/commit/d5e97e86107aec3e9c8541541933c0bc6cc4ebc1))


## v0.14.1 (2026-11-20)

### Bug Fixes

- **pdf**: A wide table's right border is printed inside the page
  ([#53](https://github.com/Krande/paradoc/pull/53),
  [`2bbb0b4`](https://github.com/Krande/paradoc/commit/2bbb0b4b0861dba02d848f85236dfc905f188d80))


## v0.14.0 (2026-11-19)

### Features

- OneDoc.add_filter, conditional text, and the web reader's appendix start from the shown heading
  ([#52](https://github.com/Krande/paradoc/pull/52),
  [`4b709c0`](https://github.com/Krande/paradoc/commit/4b709c0cf5ccc6e25e78fcac9472c154ec900971))


## v0.13.0 (2026-11-18)

### Features

- A page header, footer and title page of one's own (Chromium PDF), DOCX document properties, and
  table/MathML fixes ([#51](https://github.com/Krande/paradoc/pull/51),
  [`6b41666`](https://github.com/Krande/paradoc/commit/6b41666f0a67957434b62317915429c34cba412e))


## v0.12.1 (2026-11-18)

### Bug Fixes

- Headings, captions and references are numbered alike in the web reader, DOCX, ODT and PDF
  ([#50](https://github.com/Krande/paradoc/pull/50),
  [`145fa65`](https://github.com/Krande/paradoc/commit/145fa657defe7cff27c96aa300f810bcc37838db))

### Chores

- Bump prefix-dev/setup-pixi from 0.11.2 to 0.11.3 in the dependencies group
  ([#48](https://github.com/Krande/paradoc/pull/48),
  [`0e5a06d`](https://github.com/Krande/paradoc/commit/0e5a06d1f29e0292e13a5d2b7591c69bc289de1c))


## v0.12.0 (2026-11-08)

### Features

- The interactive 3D view matches its poster, and gets the current WebGPU viewer
  ([#47](https://github.com/Krande/paradoc/pull/47),
  [`6efec38`](https://github.com/Krande/paradoc/commit/6efec38af6a4c05f5997d423744296cb4841d264))


## v0.11.0 (2026-11-08)

### Features

- WebGPU 3D figures with poster fallback; static export finds and versions images
  ([#46](https://github.com/Krande/paradoc/pull/46),
  [`094ebab`](https://github.com/Krande/paradoc/commit/094ebab03a8fd1ff2169aa9a25b484a84c33eab7))


## v0.10.1 (2026-10-17)

### Bug Fixes

- Appendix level-4 numbering restart (#22) and figures without blank line (#20)
  ([#44](https://github.com/Krande/paradoc/pull/44),
  [`43ef098`](https://github.com/Krande/paradoc/commit/43ef098ab730588f8cce0006de408b0d44ddb19f))


## v0.10.0 (2026-10-16)

### Features

- Library view, chapter numbering, Chromium PDF engine and lazy reader
  ([#43](https://github.com/Krande/paradoc/pull/43),
  [`d422a24`](https://github.com/Krande/paradoc/commit/d422a2481b60c5f4e058db99e417103722246412))


## v0.9.0 (2026-10-01)

### Features

- Fast first switch to a 3D viewer in page view; FEA beam-solid hint
  ([#41](https://github.com/Krande/paradoc/pull/41),
  [`3c5b15b`](https://github.com/Krande/paradoc/commit/3c5b15b5ef660c2544cbba1013efd25f87a7039e))


## v0.8.0 (2026-09-30)

### Features

- ODT export; dark-mode search bar ([#40](https://github.com/Krande/paradoc/pull/40),
  [`3632f68`](https://github.com/Krande/paradoc/commit/3632f68894fa30a3491992a1fb98dd65868d7322))


## v0.7.1 (2026-09-28)

### Bug Fixes

- Render stored figures under plotly 7; build the feedstock recipe on PRs
  ([#38](https://github.com/Krande/paradoc/pull/38),
  [`87f964a`](https://github.com/Krande/paradoc/commit/87f964ac0c0933ad1f1527690f5ba7450ecf08bd))


## v0.7.0 (2026-09-28)

### Bug Fixes

- Don't block the event loop on synchronous storage calls
  ([#35](https://github.com/Krande/paradoc/pull/35),
  [`4c7145e`](https://github.com/Krande/paradoc/commit/4c7145ed6c323c8d24fe1dc1593bd313fa3c002a))

### Features

- Reader outline + page view, table column order, per-view 3D state, DOCX/PDF export fixes
  ([#36](https://github.com/Krande/paradoc/pull/36),
  [`230e17a`](https://github.com/Krande/paradoc/commit/230e17ae90fe750db8325489be853cc391099bc4))

- Release reader outline, page view, table column order and export fixes
  ([#37](https://github.com/Krande/paradoc/pull/37),
  [`01c833b`](https://github.com/Krande/paradoc/commit/01c833b4eae0e522944ad3b82a8f0db07c752d1a))


## v0.6.1 (2026-07-08)

### Bug Fixes

- Make health-probe timing configurable ([#34](https://github.com/Krande/paradoc/pull/34),
  [`9267654`](https://github.com/Krande/paradoc/commit/9267654e42d705fa8562b627b198ae581645ff11))

### Chores

- Bump the dependencies group across 1 directory with 5 updates
  ([#31](https://github.com/Krande/paradoc/pull/31),
  [`a8f3097`](https://github.com/Krande/paradoc/commit/a8f3097cabecfab9ba6a017697f624ab34ed9f01))


## v0.6.0 (2026-06-02)

### Chores

- Bump prefix-dev/setup-pixi from 0.9.3 to 0.9.4 in the dependencies group
  ([#27](https://github.com/Krande/paradoc/pull/27),
  [`10ab7c4`](https://github.com/Krande/paradoc/commit/10ab7c413af54777e4dd735c21f63a9aa96fc767))

### Features

- Figure sources ([#30](https://github.com/Krande/paradoc/pull/30),
  [`3786431`](https://github.com/Krande/paradoc/commit/378643111a63c0de783008ff060052b3cf58791b))


## v0.5.0 (2026-02-04)

### Chores

- Bump the dependencies group with 2 updates ([#25](https://github.com/Krande/paradoc/pull/25),
  [`9dfedd7`](https://github.com/Krande/paradoc/commit/9dfedd7150b575adf62ca45782321a8c0cf369d6))

### Features

- Static embedded mode ([#28](https://github.com/Krande/paradoc/pull/28),
  [`2765cc1`](https://github.com/Krande/paradoc/commit/2765cc13e6c54bd0256fd5748fe7c0ca83bed339))


## v0.4.0 (2025-11-24)

### Chores

- Minor Update to README.md
  ([`576538b`](https://github.com/Krande/paradoc/commit/576538b717aa8130b9d7434ddbfba684e292769a))

- Update README.md ([#23](https://github.com/Krande/paradoc/pull/23),
  [`e1598ed`](https://github.com/Krande/paradoc/commit/e1598edf89bbd04837563f27414e0113658d88db))

### Features

- New frontend stack ([#24](https://github.com/Krande/paradoc/pull/24),
  [`aea5eb0`](https://github.com/Krande/paradoc/commit/aea5eb00c80c13605b7462a84b11373b1bd1e6a2))


## v0.3.3 (2024-01-18)

### Bug Fixes

- Parse existing tables from markdown ([#19](https://github.com/Krande/paradoc/pull/19),
  [`dbc0372`](https://github.com/Krande/paradoc/commit/dbc0372f089bd3811740aab88bcb63972f39eaa7))


## v0.3.2 (2024-01-18)

### Chores

- Remove hardcoded "temp" subdir between work and _dist and _build
  ([#18](https://github.com/Krande/paradoc/pull/18),
  [`2aa7be5`](https://github.com/Krande/paradoc/commit/2aa7be5f169472261fc3f3bbf6a858b03e5cb8f2))


## v0.3.1 (2024-01-12)

### Bug Fixes

- Iframe scrolling for the optional navbar support
  ([#17](https://github.com/Krande/paradoc/pull/17),
  [`8c24f82`](https://github.com/Krande/paradoc/commit/8c24f8220b4ad248ed5d68d0a340ddaf1aaa9f52))


## v0.3.0 (2024-01-12)

### Features

- Add optional navbar to html export ([#16](https://github.com/Krande/paradoc/pull/16),
  [`605474c`](https://github.com/Krande/paradoc/commit/605474c71779f10c51b846079e0e73bfe644fedc))


## v0.2.0 (2024-01-11)

### Features

- Support math rendering in html and various bug fixes
  ([#15](https://github.com/Krande/paradoc/pull/15),
  [`70e0e90`](https://github.com/Krande/paradoc/commit/70e0e907ec1132de3aff1e1042339ec5721f9df7))


## v0.1.3 (2023-12-26)

### Bug Fixes

- Pdf and html export is working and minor fixes ([#14](https://github.com/Krande/paradoc/pull/14),
  [`65f0493`](https://github.com/Krande/paradoc/commit/65f0493a43c79f4ca5037df73add5d934ba94d5f))


## v0.1.2 (2023-12-20)

### Bug Fixes

- Formatting in exported docx paragraphs and bullet lists
  ([#13](https://github.com/Krande/paradoc/pull/13),
  [`41e2c3e`](https://github.com/Krande/paradoc/commit/41e2c3ebe3417eefc53ec647c04dfd21604d3e9c))


## v0.1.1 (2023-12-19)

### Bug Fixes

- Pin conda versions of pandoc ([#12](https://github.com/Krande/paradoc/pull/12),
  [`c2ac758`](https://github.com/Krande/paradoc/commit/c2ac758c56300e9a4d2af99514c26175d217df83))


## v0.1.0 (2023-12-19)

### Bug Fixes

- Images are now found by setting sandbox=False in the pypandoc config options
  ([`e697ada`](https://github.com/Krande/paradoc/commit/e697adabc9a8354b8599f2daa97c68533a1337e8))

### Chores

- Add ci tools
  ([`b40e84a`](https://github.com/Krande/paradoc/commit/b40e84aa582e29c195e7be72b41bb13f6b970060))

- Move everything to pyproject.toml and add action_config.toml
  ([`787fbfd`](https://github.com/Krande/paradoc/commit/787fbfdbdcca3466ef3c12282bae01dd026dbea6))

### Features

- Make a minimal cli wrapper ([#11](https://github.com/Krande/paradoc/pull/11),
  [`dddd804`](https://github.com/Krande/paradoc/commit/dddd804cc856eec264bf199dd90e6e22547b670a))

- Use a single definition of logger creation
  ([`17b7b0f`](https://github.com/Krande/paradoc/commit/17b7b0f8015f231dcd4298c620d081bdbf1f7b72))
