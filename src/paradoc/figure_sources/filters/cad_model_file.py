"""CAD model figure source: STEP / IFC → glb + PNG."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
from pathlib import Path

from ..model_record import record_mismatches, record_path
from ..models import CADModelFile
from .base import FigureSourceFilter, RenderResult, register_filter

logger = logging.getLogger(__name__)


def _find_vendored_embed() -> Path | None:
    """Locate paradoc's vendored adapy-embed bundle, or ``None``.

    Walks upward from this file looking for
    ``src/frontend/vendor/ada-viewer/index.js`` — the same artifact the
    SPA inlines at build time. That file is part of the source tree only
    (it is not shipped in the installed package), so it is found when the
    figure-source filter runs from a paradoc workspace clone.

    From an installed package this returns ``None``, with a warning that says so: the chromium helper
    then uses adapy's own embed bundle, and if adapy has none the render fails with adapy's error
    (build it with ``npm run build:embed`` in adapy's ``src/frontend/``) and the poster falls back to
    the trimesh render.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "src" / "frontend" / "vendor" / "ada-viewer" / "index.js"
        if candidate.is_file():
            return candidate
    logger.warning(
        "paradoc's vendored ada-viewer embed (src/frontend/vendor/ada-viewer/index.js) is only in a source "
        "checkout, not in an installed package; the chromium poster uses adapy's own embed bundle instead."
    )
    return None


def _preset_dict(preset) -> dict | None:
    """The preset as the plain dict adapy's offscreen renderers take (same field names as the model)."""
    return None if preset is None else preset.model_dump(exclude={"name"})


def _shows_nothing(image) -> bool:
    """Whether ``image`` is one single colour inside its outer 15 %, where the viewer has its buttons."""
    w, h = image.size
    inner = image.convert("RGB").crop((w * 15 // 100, h * 15 // 100, w * 85 // 100, h * 85 // 100))
    return all(low == high for low, high in inner.getextrema())


def _chromium_image(glb: Path, preset):
    """``glb`` drawn by the viewer embed in headless Chromium, as a PIL image.

    adapy starts Chromium and reports the viewer as ready once the model is loaded, whether or not the
    WebGPU canvas reaches the screenshot. Without Vulkan compositing it doesn't: the picture then has
    the viewer's buttons on an empty page. That is an error here, not a poster.
    """
    from ada.visit.rendering.chromium_offscreen_utils import glb_to_image_via_browser

    # paradoc's vendored embed is preferred: adapy's own is built by `npm run build:embed` and is not
    # in its released packages.
    image = glb_to_image_via_browser(glb, embed_bundle=_find_vendored_embed(), preset=_preset_dict(preset))
    if _shows_nothing(image):
        raise RuntimeError(
            f"the chromium renderer returned a picture without the model for {glb.name}: headless Chromium "
            "did not show the viewer's WebGPU canvas. It does so only when it composites with Vulkan "
            "(--enable-features=Vulkan --use-vulkan=swiftshader), and the installed ada-py chooses its flags. "
            "Use `renderer: pygfx` for this figure."
        )
    return image


def _check_prebuilt(source: Path, source_inp: Path, key: str) -> None:
    """Fail if the `.glb` beside ``source`` was made from another state of it, as far as is recorded.

    ``source_inp`` is the path as the document gives it.
    """
    glb = source.with_suffix(".glb")
    command = f"`{_record_command(source_inp)}`"
    mismatches = record_mismatches(source)
    if mismatches is None:
        logger.warning(
            f"{key}: shows {glb.name} for {source.name} without knowing whether it was made from the file as it "
            f"is now. If it was, run {command} in the document's folder to have that checked in every build."
        )
    elif mismatches:
        found = ", ".join(f"{path.name} {problem}" for path, problem in mismatches.items())
        raise RuntimeError(
            f"{glb.name} may not show {source.name} as it is now. It doesn't match {record_path(source).name}: "
            f"{found}. {_ways_out(source, mismatches, command)}"
        )
    else:
        logger.info(f"{key}: shows {glb.name}, recorded as made from {source.name}")


def _record_command(source_inp: Path) -> str:
    path = source_inp.as_posix()
    return "paradoc record-glb " + (path if re.fullmatch(r"[\w./:-]+", path) else f'"{path}"')


def _ways_out(source: Path, mismatches: dict[Path, str], command: str) -> str:
    glb, png = source.with_suffix(".glb"), source.with_suffix(".png")
    if list(mismatches) == [png]:
        return (
            f"If {png.name} is a picture of {glb.name}, run {command} in the document's folder. If not, replace it "
            "first, or delete it to have ada-py draw one."
        )
    made = f"{glb.name} and {png.name}" if png.is_file() else glb.name
    convert = f"delete {glb.name} to have {source.name} converted by ada-py"
    if glb in mismatches:
        return (
            f"If you made {made} from {source.name} as it is now, run {command} in the document's folder. If not, "
            f"do that first, or {convert}."
        )
    return f"Make {made} from {source.name} again and run {command} in the document's folder, or {convert}."


@register_filter
class CADModelFileFilter(FigureSourceFilter):
    figure_source = "cad_model_file"

    def render(self, spec, *, key):
        if not isinstance(spec, CADModelFile):
            raise TypeError(f"CADModelFileFilter received non-CAD spec: {type(spec).__name__}")

        # Fail on an unknown camera preset before any (slow) rendering.
        preset = self._resolve_camera_preset(spec.camera_pos, self.doc_root)

        source_path = Path(spec.source_inp)
        if not source_path.is_absolute():
            # Resolve relative to bundle root (paradoc convention).
            source_path = (self.bundle_root / source_path).resolve()

        if not source_path.exists():
            raise FileNotFoundError(f"CAD source file not found: {source_path}")

        # Layout: <bundle_root>/assets/3d/<key>.glb and assets/3d/<key>.png.
        out_dir = self.bundle_root / "assets" / "3d"
        out_dir.mkdir(parents=True, exist_ok=True)

        glb_path = out_dir / f"{key}.glb"
        png_path = out_dir / f"{key}.png"

        # What an earlier build left must not stand in for what this one can't make.
        glb_path.unlink(missing_ok=True)
        png_path.unlink(missing_ok=True)

        # Fast path: a pre-rendered `<source>.glb` (and optional .png)
        # next to the input bypasses the adapy tessellation entirely.
        # Useful when the build env doesn't have ada-py installed, when
        # adapy doesn't tessellate the specific STEP file cleanly, or
        # when the asset is genuinely static and re-rendering on every
        # build is wasted work.
        prebuilt_glb = source_path.with_suffix(".glb")
        if prebuilt_glb.is_file():
            _check_prebuilt(source_path, spec.source_inp, key)
            shutil.copyfile(prebuilt_glb, glb_path)
            self._poster_of_prebuilt(source_path, glb_path, png_path, spec, preset)
        else:
            self._render_with_adapy(
                source_path,
                glb_path,
                png_path,
                preset,
                renderer=spec.renderer,
            )

        glb_bytes = glb_path.read_bytes()
        png_rel = f"assets/3d/{png_path.name}"
        # `image_path` lives in the metadata dict so it persists into
        # the SQLite ThreeDData row — that's what `/api/docs/.../3d/{key}/meta`
        # reads in REST mode. Without it the REST response carries no
        # imageUrl and the frontend falls back to its cube-icon
        # placeholder. The static-export pass already promotes the
        # same key to a top-level `image_path` in three_d.json, so
        # static mode keeps working unchanged.
        return RenderResult(
            png_path=png_rel,
            glb_path=f"assets/3d/{glb_path.name}",
            glb_sha256=hashlib.sha256(glb_bytes).hexdigest(),
            glb_size=len(glb_bytes),
            caption=spec.figure_title,
            camera_pos=spec.camera_pos,
            source_type=self.figure_source,
            metadata={"source_inp": str(source_path), "image_path": png_rel},
        )

    def _poster_of_prebuilt(self, source: Path, glb: Path, png_out: Path, spec, preset) -> None:
        """The poster of a figure with a ready-made `.glb`: the `.png` beside it, or drawn from ``glb``.

        ``renderer: chromium`` is always drawn: a ready-made picture hardly comes from the viewer. If that
        fails, the figure gets the same poster as with the default renderer, with a warning.
        """
        if spec.renderer == "chromium":
            try:
                self._render_png_with_preset(glb, png_out, preset, renderer="chromium")
                return
            except Exception as exc:
                logger.warning("chromium poster render failed for %s: %s", glb.name, exc, exc_info=True)

        prebuilt_png = source.with_suffix(".png")
        if prebuilt_png.is_file():
            if spec.camera_pos != type(spec).model_fields["camera_pos"].default:
                logger.warning(f"{glb.stem}: {prebuilt_png.name} is used as it is, not drawn from {spec.camera_pos!r}")
            shutil.copyfile(prebuilt_png, png_out)
            return
        try:
            self._render_png_with_preset(glb, png_out, preset, renderer="pygfx")
        except Exception as exc:
            raise RuntimeError(
                f"no picture of {source.with_suffix('.glb').name} for this figure: there is no {prebuilt_png.name} "
                f"beside it, and drawing one failed: {exc}"
            ) from exc

    def _render_with_adapy(
        self,
        source: Path,
        glb_out: Path,
        png_out: Path,
        preset,
        *,
        renderer: str = "pygfx",
    ) -> None:
        """Run adapy to produce the glb + PNG.

        Adapy is an optional runtime dep (only build-time needs it). We
        import lazily so test environments without adapy can still parse
        markdown and run unrelated tests.

        The poster is framed by ``preset`` (a :class:`paradoc.camera.CameraPreset`) with either
        backend: ``renderer="chromium"`` drives the production embed in headless Chromium, any
        other value uses adapy's default offscreen renderer.
        """
        try:
            import ada
        except ImportError as exc:  # pragma: no cover - exercised manually
            raise RuntimeError(
                "ada-py is required to render CAD figure sources. " "Install it in the doc build environment."
            ) from exc

        suffix = source.suffix.lower()
        if suffix in (".step", ".stp"):
            assembly = ada.from_step(source)
        elif suffix in (".ifc",):
            assembly = ada.from_ifc(source)
        else:
            raise NotImplementedError(f"Unsupported CAD format: {suffix}")

        # Glb for the interactive viewer.
        assembly.to_gltf(glb_out)

        # Static PNG for Word/PDF/HTML — adapy returns a PIL Image.
        self._render_png_with_preset(glb_out, png_out, preset, renderer=renderer)

    @staticmethod
    def _resolve_camera_preset(camera_pos: str, doc_root: Path | None = None):
        """The :class:`CameraPreset` named ``camera_pos`` (built-in, or custom in ``paradoc.toml``).

        An unknown name is an error naming the valid ones: silently drawing a different view than the
        one asked for would put a wrong picture in the document.
        """
        from paradoc.camera.presets import load_camera_presets

        toml = doc_root / "paradoc.toml" if doc_root is not None else None
        presets = load_camera_presets(toml)
        preset = presets.get(camera_pos)
        if preset is None:
            raise ValueError(f"unknown camera_pos {camera_pos!r}; valid presets: {', '.join(sorted(presets))}")
        return preset

    def _render_png_with_preset(self, glb: Path, png_out: Path, preset, *, renderer: str) -> None:
        """Render ``glb`` framed by ``preset`` with adapy's offscreen renderer and save it as a PNG."""
        if renderer == "chromium":
            image = _chromium_image(glb, preset)
        else:
            try:
                from ada.visit.rendering.offscreen import glb_to_image
            except ImportError as exc:
                raise RuntimeError(
                    "ada-py is not installed or cannot frame a poster with a camera preset; "
                    "install a newer one (it needs ada.visit.rendering.offscreen.glb_to_image)."
                ) from exc
            image = glb_to_image(glb, backend="auto", preset=_preset_dict(preset))
        image.save(png_out)
