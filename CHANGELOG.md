# CHANGELOG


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
