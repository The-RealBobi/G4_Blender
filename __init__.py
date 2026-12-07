bl_info = {
    "name": "Level-5 G4 Blender Tools",
    "author": "Bobi",
    "version": (2, 1, 3),
    "blender": (4, 0, 0),
    "location": "File > Import/Export; View3D > Sidebar > Level-5",
    "description": "Import, animate and port Level-5 G4 game assets.",
    "category": "Import-Export",
}

import json
import math
import os
import re
import shutil
import subprocess
import sys
import zlib
import tempfile
import time
import traceback
from contextlib import contextmanager, nullcontext
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, StringProperty
from bpy.types import AddonPreferences, Menu, Operator, OperatorFileListElement
from bpy_extras.io_utils import ImportHelper
from mathutils import Matrix, Quaternion, Vector

try:
    from .formats.cfgbin import CfgBinDocument, parse_cfgbin_file
    from .formats.g4_axes import blender_from_g4_matrix
except ImportError:
    from formats.cfgbin import CfgBinDocument, parse_cfgbin_file
    from formats.g4_axes import blender_from_g4_matrix

ADDON_ID = __name__
MODEL_EXTENSIONS = {".g4md", ".g4pkm"}
CHARACTER_PART_ACCESSORY_CACHE: dict[Path, dict[str, str]] = {}
CHARACTER_PART_BODY_VARIANT_CACHE: dict[Path, dict[tuple[str, str], dict[int, str]]] = {}
CHARACTER_BODY_PROFILE_CACHE: dict[Path, dict[int, int]] = {}
CHARACTER_BODY_MESH_PROFILE_CACHE: dict[Path, dict[int, int]] = {}
CHARACTER_SKIN_COLOR_CACHE: dict[tuple[Path, str], tuple[float, float, float, float] | None] = {}


def character_part_info_rows(config_path: Path) -> list[tuple[str, list[object]]]:
    """Read modular part rows from the native CFGBIN or its XML sidecar."""
    if config_path.name.lower().endswith(".cfg.bin"):
        try:
            document = parse_cfgbin_file(config_path)
        except (OSError, ValueError):
            return []
        if not isinstance(document, CfgBinDocument):
            return []
        names = {
            "CHARA_PARTS_CLOTHES_INFO",
            "CHARA_PARTS_SHOES_INFO",
            "CHARA_PARTS_GLOVE_INFO",
        }
        return [
            (entry.name, [value.value for value in entry.values])
            for entry in document.entries
            if entry.name in names
        ]

    try:
        text = config_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    rows = []
    for match in re.finditer(
        r'<entry index="\d+" name="(CHARA_PARTS_(?:CLOTHES|SHOES|GLOVE)_INFO)">\s*<values>(.*?)</values>',
        text,
        re.DOTALL,
    ):
        values = {}
        body = match.group(2)
        for index, value in re.findall(r'<value index="(\d+)" type="String">([^<]+)</value>', body):
            values[int(index)] = value.replace("\\", "/").lower()
        for index, value in re.findall(
            r'<value index="(\d+)" type="(?:Integer|Unsigned Integer)">([^<]+)</value>', body
        ):
            try:
                values[int(index)] = int(value)
            except ValueError:
                continue
        rows.append((match.group(1), [values.get(index) for index in range(max(values, default=-1) + 1)]))
    return rows


def update_import_progress(context, completed: int, total: int, status: str, redraw: bool = True) -> None:
    context.window_manager.progress_update(min(max(0, completed), max(1, total)))
    context.workspace.status_text_set(status)
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            area.tag_redraw()
    if not redraw:
        return
    try:
        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
    except RuntimeError:
        pass


def should_redraw_import_progress(completed: int, total: int) -> bool:
    if total <= 25:
        return True
    return completed <= 1 or completed >= total or completed % 10 == 0


def draw_progress_overlay(operator):
    context = bpy.context
    if (
        context.window is None
        or context.area is None
        or context.area.type != "VIEW_3D"
        or context.window.as_pointer() != operator._progress_window_pointer
        or context.area.as_pointer() != operator._progress_area_pointer
    ):
        return

    import blf
    import gpu
    from gpu_extras.batch import batch_for_shader

    region = context.region
    width, height = 520, 118
    left, bottom = (region.width - width) / 2, (region.height - height) / 2

    def rectangle(x1, y1, x2, y2, color):
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")
        batch = batch_for_shader(
            shader,
            "TRI_FAN",
            {"pos": ((x1, y1), (x2, y1), (x2, y2), (x1, y2))},
        )
        shader.bind()
        shader.uniform_float("color", color)
        batch.draw(shader)

    gpu.state.blend_set("ALPHA")
    rectangle(left, bottom, left + width, bottom + height, (0.035, 0.035, 0.035, 0.94))
    rectangle(left, bottom + height - 1, left + width, bottom + height, (0.20, 0.20, 0.20, 1.0))

    def label(text, x, y, size, color):
        blf.size(0, size)
        while text and blf.dimensions(0, text)[0] > width - 40:
            text = text[:-2] + "…"
        blf.color(0, *color)
        blf.position(0, x, y, 0)
        blf.draw(0, text)

    label("Operation in progress", left + 16, bottom + height - 24, 14, (1, 1, 1, 1))
    label(getattr(operator, "progress_text", "Working…"), left + 16, bottom + 66, 12, (0.82, 0.82, 0.82, 1))

    bar_left, bar_bottom, bar_width, bar_height = left + 16, bottom + 42, width - 32, 8
    rectangle(bar_left, bar_bottom, bar_left + bar_width, bar_bottom + bar_height, (0.15, 0.15, 0.15, 1))
    rectangle(
        bar_left,
        bar_bottom,
        bar_left + bar_width * min(1.0, max(0.0, getattr(operator, "progress_value", 0.0))),
        bar_bottom + bar_height,
        (0.22, 0.42, 0.72, 1),
    )
    button = (left + 16, bottom + 12, left + width - 16, bottom + 34)
    operator._progress_cancel_bounds = (
        region.x + button[0], region.y + button[1],
        region.x + button[2], region.y + button[3],
    )
    rectangle(*button, (0.18, 0.18, 0.18, 1))
    label("Cancel", left + width / 2 - 17, bottom + 18, 12, (1, 1, 1, 1))
    gpu.state.blend_set("NONE")


def begin_progress_dialog(operator, context) -> None:
    screen = context.screen
    area = context.area if context.area is not None and context.area.type == "VIEW_3D" else next(
        (area for area in screen.areas if area.type == "VIEW_3D"), None
    ) if screen is not None else None
    if context.window is None or area is None:
        return
    operator._cancel_requested = False
    operator._progress_window_pointer = context.window.as_pointer()
    operator._progress_area_pointer = area.as_pointer()
    operator._progress_cancel_bounds = None
    operator._progress_draw_handle = bpy.types.SpaceView3D.draw_handler_add(
        draw_progress_overlay, (operator,), "WINDOW", "POST_PIXEL"
    )
    area.tag_redraw()


def end_progress_dialog(operator) -> None:
    handle = getattr(operator, "_progress_draw_handle", None)
    if handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(handle, "WINDOW")
        operator._progress_draw_handle = None


def progress_cancel_clicked(operator, context, event) -> bool:
    if (
        event.type != "LEFTMOUSE"
        or event.value != "PRESS"
        or context.window is None
        or context.window.as_pointer() != getattr(operator, "_progress_window_pointer", None)
    ):
        return False
    bounds = getattr(operator, "_progress_cancel_bounds", None)
    if bounds is None:
        return False
    x1, y1, x2, y2 = bounds
    return x1 <= event.mouse_x <= x2 and y1 <= event.mouse_y <= y2


def start_import_progress(operator, context, total: int, status: str, task):
    if context.window is None:
        try:
            while True:
                next(task)
        except StopIteration as result:
            if result.value and isinstance(result.value, str):
                operator.report({"INFO"}, result.value)
            return result.value if isinstance(result.value, set) else {"FINISHED"}
        except Exception as error:
            task.close()
            append_import_log(f"model import failed: {error}\n{traceback.format_exc()}")
            operator.report({"ERROR"}, str(error))
            return {"CANCELLED"}

    window_manager = context.window_manager
    operator._import_progress_task = task
    operator._import_progress_timer = window_manager.event_timer_add(0.05, window=context.window)
    operator._import_progress_total = max(1, total)
    operator.progress_text = status
    operator.progress_value = 0.0
    operator.progress_window_open = True
    operator._cancel_requested = False
    window_manager.progress_begin(0, operator._import_progress_total)
    update_import_progress(context, 0, operator._import_progress_total, status, redraw=False)
    window_manager.modal_handler_add(operator)
    begin_progress_dialog(operator, context)
    return {"RUNNING_MODAL"}


def finish_import_progress(operator, context):
    window_manager = context.window_manager
    timer = getattr(operator, "_import_progress_timer", None)
    if timer is not None:
        window_manager.event_timer_remove(timer)
        operator._import_progress_timer = None
    window_manager.progress_end()
    context.workspace.status_text_set(None)
    if hasattr(operator, "progress_window_open"):
        operator.progress_window_open = False
    end_progress_dialog(operator)


def modal_import_progress(operator, context, event):
    if progress_cancel_clicked(operator, context, event):
        operator._cancel_requested = True
    if event.type == "ESC" or getattr(operator, "_cancel_requested", False):
        task = getattr(operator, "_import_progress_task", None)
        if task is not None:
            task.close()
        finish_import_progress(operator, context)
        operator.report({"WARNING"}, "Import cancelled; completed items remain in the scene")
        return {"CANCELLED"}
    if event.type != "TIMER":
        return {"PASS_THROUGH"}

    try:
        completed, total, status = next(operator._import_progress_task)
        total = max(1, total)
        if total != operator._import_progress_total:
            context.window_manager.progress_end()
            context.window_manager.progress_begin(0, total)
            operator._import_progress_total = total
        update_import_progress(context, completed, total, status, redraw=False)
        if hasattr(operator, "progress_text"):
            operator.progress_text = status
            operator.progress_value = min(1.0, max(0.0, completed / total))
    except StopIteration as result:
        finish_import_progress(operator, context)
        operator._import_progress_task = None
        if result.value and isinstance(result.value, str):
            operator.report({"INFO"}, result.value)
        return result.value if isinstance(result.value, set) else {"FINISHED"}
    except Exception as error:
        task = getattr(operator, "_import_progress_task", None)
        if task is not None:
            task.close()
        finish_import_progress(operator, context)
        append_import_log(f"model import failed: {error}\n{traceback.format_exc()}")
        operator.report({"ERROR"}, str(error))
        return {"CANCELLED"}
    return {"RUNNING_MODAL"}


@contextmanager
def suspended_global_undo(context):
    edit_preferences = getattr(getattr(context, "preferences", None), "edit", None)
    if edit_preferences is None or not hasattr(edit_preferences, "use_global_undo"):
        yield
        return
    previous = edit_preferences.use_global_undo
    edit_preferences.use_global_undo = False
    try:
        yield
    finally:
        edit_preferences.use_global_undo = previous

if __package__:
    from .porting import g4_port_addon
    from .porting.g4_roundtrip import NATIVE_ROUNDTRIP_SIGNATURE_VERSION, native_mesh_signature
    from .shading.character_profile import annotate_current_toon_material
    from .shading.character_textures import (
        character_texture_base_key,
        character_normal_encoding,
        character_texture_role,
    )
    from .shading.map_surfaces import classify_map_surface
    from .shading.map_nodes import build_native_map_material
    from .shading.character_lighting import build_character_lighting, color_transfer
    from .shading import viewport_outline
    from .shading import playback
    from .shading.character_outline import add_outline_outputs, configure_screen_outline, remove_screen_outline
else:
    from porting import g4_port_addon
    from porting.g4_roundtrip import NATIVE_ROUNDTRIP_SIGNATURE_VERSION, native_mesh_signature
    from shading.character_profile import annotate_current_toon_material
    from shading.character_textures import (
        character_texture_base_key,
        character_normal_encoding,
        character_texture_role,
    )
    from shading.map_surfaces import classify_map_surface
    from shading.map_nodes import build_native_map_material
    from shading.character_lighting import build_character_lighting, color_transfer
    from shading import viewport_outline
    from shading import playback
    from shading.character_outline import add_outline_outputs, configure_screen_outline, remove_screen_outline

if __package__:
    from .animation import g4_animation_addon
    from .animation import humanoid_avatar_addon
    from .porting.g4_model_probe import extract_g4tx, map_scene_placements, uniform_used_joint_hashes
else:
    from animation import g4_animation_addon
    from animation import humanoid_avatar_addon
    from porting.g4_model_probe import extract_g4tx, map_scene_placements, uniform_used_joint_hashes

g4_port_addon.ADDON_ID = ADDON_ID
g4_animation_addon.ADDON_ID = ADDON_ID


def outline_mode_changed(preferences, _context) -> None:
    refresh = globals().get("refresh_existing_level5_outlines")
    if refresh is not None:
        refresh(preferences.outline_mode)


def default_probe_script() -> str:
    env_path = os.environ.get("LEVEL5_G4_PROBE")
    candidates = []
    if env_path:
        candidates.append(Path(env_path))
    addon_path = Path(__file__).resolve()
    candidates.extend(
        [
            addon_path.parent / "porting" / "g4_model_probe.py",
        ]
    )
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return ""


def default_export_dir() -> str:
    env_path = os.environ.get("LEVEL5_G4_EXPORT_DIR")
    if env_path:
        return env_path
    return str(Path.home() / "level5_g4_exports")


def default_chara_model_xml() -> str:
    env_path = os.environ.get("LEVEL5_G4_CHARA_MODEL")
    candidates = []
    if env_path:
        candidates.append(Path(env_path))

    raw_data_root = os.environ.get("LEVEL5_G4_RAW_ROOT", "")
    if raw_data_root:
        candidates.extend(sorted(
            (Path(raw_data_root).expanduser() / "common" / "gamedata" / "character").glob("chara_model*.xml")
        ))

    addon_path = Path(__file__).resolve()
    search_dirs = [addon_path.parent, addon_path.parent / "TOOLS", addon_path.parents[1] / "TOOLS"]
    for directory in search_dirs:
        candidates.append(directory / "chara_model_1.03.49.00.cfg.bin.xml")
        candidates.extend(sorted(directory.glob("chara_model*.xml")))

    seen = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists():
            return str(candidate)
    return ""


def default_chara_model_lookup() -> str:
    env_path = os.environ.get("LEVEL5_G4_CHARA_LOOKUP")
    candidates = []
    if env_path:
        candidates.append(Path(env_path))

    addon_path = Path(__file__).resolve()
    candidates.extend(
        [
            addon_path.parent / "data" / "chara_model_lookup.json",
            addon_path.parents[1] / "data" / "chara_model_lookup.json",
        ]
    )

    seen = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists():
            return str(candidate)
    return ""


def resolve_chara_model_lookup(prefs) -> Path | None:
    configured = bpy.path.abspath(getattr(prefs, "chara_model_lookup", "") or "")
    path = Path(configured) if configured else Path()
    if path.is_file():
        return path
    fallback = Path(default_chara_model_lookup())
    return fallback if fallback.is_file() else None


def default_python() -> str:
    for candidate in ("/usr/bin/python3", "/opt/homebrew/bin/python3", sys.executable, "python3"):
        if candidate and Path(candidate).exists():
            return candidate
    return "python3"


def addon_preferences() -> "G4ImporterPreferences":
    addon = bpy.context.preferences.addons.get(ADDON_ID)
    if addon is not None:
        return addon.preferences

    class Defaults:
        python_path = default_python()
        probe_script = default_probe_script()
        export_dir = default_export_dir()
        raw_data_root = os.environ.get("LEVEL5_G4_RAW_ROOT", "")
        chara_model_lookup = default_chara_model_lookup()
        chara_model_xml = default_chara_model_xml()
        pack_imported_textures = True
        cleanup_import_cache = True
        apply_bone_orientation = True
        outline_mode = "SCREEN"
        viewport_outlines = False
        fast_game_playback = True

    return Defaults()


def resolve_probe_script(prefs: "G4ImporterPreferences") -> Path:
    configured_probe = bpy.path.abspath(getattr(prefs, "probe_script", "") or "")
    probe_script = Path(configured_probe) if configured_probe else Path()
    if probe_script.is_file():
        return probe_script

    fallback_path = default_probe_script()
    if fallback_path:
        fallback = Path(fallback_path)
        legacy_path = Path(__file__).resolve().parent / "g4_model_probe.py"
        if fallback.is_file() and (not configured_probe or probe_script == legacy_path):
            return fallback

    raise RuntimeError(
        "Exporter script not found. Set the addon preference 'Exporter Script' "
        "to g4_model_probe.py, check the add-on's porting folder, or define LEVEL5_G4_PROBE."
    )


def exporter_environment(
    prefs: "G4ImporterPreferences", export_dir: Path, model_path: Path | None = None,
) -> dict:
    env = os.environ.copy()
    raw_data_root = bpy.path.abspath(getattr(prefs, "raw_data_root", "") or "")
    if not raw_data_root and model_path is not None:
        inferred_roots = model_data_roots(model_path, prefs)
        if inferred_roots:
            raw_data_root = str(inferred_roots[0])
    if raw_data_root:
        env["LEVEL5_G4_RAW_ROOT"] = raw_data_root
    chara_model_lookup = resolve_chara_model_lookup(prefs)
    if chara_model_lookup is not None:
        env["LEVEL5_G4_CHARA_LOOKUP"] = str(chara_model_lookup)
    active_chara_models = sorted(
        (Path(raw_data_root) / "common" / "gamedata" / "character").glob("chara_model*.xml")
    ) if raw_data_root else []
    chara_model_xml = (
        str(active_chara_models[0])
        if active_chara_models
        else bpy.path.abspath(getattr(prefs, "chara_model_xml", "") or default_chara_model_xml())
    )
    if chara_model_xml:
        env["LEVEL5_G4_CHARA_MODEL"] = chara_model_xml
    env["LEVEL5_G4_SKELETON_CACHE"] = str(export_dir / "g4_skeleton_cache.json")
    return env


class G4ImporterPreferences(AddonPreferences):
    bl_idname = ADDON_ID

    python_path: StringProperty(
        name="Python",
        subtype="FILE_PATH",
        default=default_python(),
        description="Python executable used to run g4_model_probe.py",
    )
    dds_encoder: StringProperty(
        name="DDS Encoder",
        subtype="FILE_PATH",
        description="Optional path to Microsoft DirectXTex texconv.exe or Xcode TextureConverter",
    )
    probe_script: StringProperty(
        name="Exporter Script",
        subtype="FILE_PATH",
        default=default_probe_script(),
        description="Path to the bundled or external g4_model_probe.py",
    )
    export_dir: StringProperty(
        name="Export Cache",
        subtype="DIR_PATH",
        default=default_export_dir(),
        description="Directory where native mesh caches, textures and reports are generated",
    )
    raw_data_root: StringProperty(
        name="Raw Data Root",
        subtype="DIR_PATH",
        default="",
        description="Optional raw/data root. Required when importing by model name instead of selecting a file",
    )
    chara_model_xml: StringProperty(
        name="Chara Model XML",
        subtype="FILE_PATH",
        default=default_chara_model_xml(),
        description="Fallback XML used only when Raw Data Root has no current chara_model config",
    )
    chara_model_lookup: StringProperty(
        name="Chara Model Lookup",
        subtype="FILE_PATH",
        default=default_chara_model_lookup(),
        description="Optional preprocessed chara_model lookup JSON. It can be placed next to the addon",
    )
    pack_imported_textures: BoolProperty(
        name="Pack Imported Textures",
        default=True,
        description="Pack imported DDS images into the Blender file after loading the model",
    )
    cleanup_import_cache: BoolProperty(
        name="Clean Temporary Imports",
        default=True,
        description="Delete generated native mesh cache, report and textures after Blender has loaded and packed them",
    )
    apply_bone_orientation: BoolProperty(
        name="Apply Bone Orientation",
        default=False,
        description="Orient bones for display; leave disabled when the rig will receive G4MT animation",
    )
    legacy_animation_export: BoolProperty(
        name="Enable legacy animation exporter",
        default=False,
        description="Enable the original Blender CHR/EVENT animation exporter",
    )
    decoder_script: StringProperty(
        name="G4MT Decoder",
        subtype="FILE_PATH",
        default=g4_animation_addon.default_decoder_script(),
        description="Path to bundled or external g4mt_motion.py",
    )
    camera_decoder_script: StringProperty(
        name="G4CM Decoder",
        subtype="FILE_PATH",
        default=g4_animation_addon.default_camera_decoder_script(),
        description="Path to bundled or external g4cm_camera.py",
    )
    keep_decode_json: BoolProperty(
        name="Keep Animation Decode JSON",
        default=False,
        description="Keep intermediate G4MT/G4CM JSON files for investigation",
    )
    event_character_parts: StringProperty(
        default="{}",
        options={"HIDDEN"},
        description="Persistent body and shoes selections keyed by event actor ID",
    )
    outline_mode: EnumProperty(
        name="Character Outline",
        items=(
            ("SCREEN", "Game", "Color-aware character lines from screen-space surface data in renders", 0),
            (
                "SIMPLE",
                "Simple",
                "Non-destructive object silhouette in the viewport and render",
                1,
            ),
            ("OFF", "Off", "Do not add render or viewport outlines", 3),
        ),
        default="SCREEN",
        update=outline_mode_changed,
    )
    viewport_outlines: BoolProperty(
        name="Viewport Outlines",
        description="Draw character outlines in the viewport; final render outlines are controlled separately",
        default=False,
        update=outline_mode_changed,
    )
    fast_game_playback: BoolProperty(
        name="Responsive Timeline",
        description="Drop timeline frames when necessary while keeping the complete Game shader active",
        default=True,
    )
    outline_thickness: FloatProperty(
        name="Outline Thickness",
        description="Main character silhouette thickness in render pixels; internal lines scale proportionally",
        default=1.65,
        min=0.25,
        max=6.0,
        step=5,
        precision=2,
        update=outline_mode_changed,
    )
    character_import_parts: StringProperty(
        default="{}",
        options={"HIDDEN"},
        description="Persistent character-part selections used by model imports",
    )
    port_script: StringProperty(
        name="G4 Port Script",
        subtype="FILE_PATH",
        default=g4_port_addon.default_port_script(),
        description="Path to bundled or external g4_port.py; bundled installations detect it automatically",
    )
    config_dir: StringProperty(
        name="Port Preset Folder",
        subtype="DIR_PATH",
        default=g4_port_addon.default_config_dir(),
        description="Folder containing G4 port presets",
    )
    output_root: StringProperty(
        name="Port Package Folder",
        subtype="DIR_PATH",
        default=os.environ.get("LEVEL5_G4_OUT_ROOT", g4_port_addon.default_output_root()),
        description="Destination folder. The exporter writes data/common and data/dx11 inside it",
    )
    cache_dir: StringProperty(
        name="Port Export Cache",
        subtype="DIR_PATH",
        default=g4_port_addon.default_cache_dir(),
        description="Temporary folder for mesh data, weights, generated presets and reports",
    )
    keep_temporary_files: BoolProperty(
        name="Keep Port Temporary Files",
        default=False,
        description="Keep generated mesh data/config/weights files after export",
    )

    def draw(self, context):
        layout = self.layout
        shared_box = layout.box()
        shared_box.label(text="Shared Runtime")
        shared_box.prop(self, "python_path")
        shared_box.prop(self, "dds_encoder")
        shared_box.prop(self, "probe_script")
        shared_box.prop(self, "raw_data_root")
        shared_box.prop(self, "chara_model_xml")

        import_box = layout.box()
        import_box.label(text="Import")
        import_box.prop(self, "export_dir")
        import_box.prop(self, "chara_model_lookup")
        import_box.prop(self, "pack_imported_textures")
        import_box.prop(self, "cleanup_import_cache")
        import_box.prop(self, "apply_bone_orientation")
        import_box.prop(self, "outline_mode")
        import_box.prop(self, "viewport_outlines")
        import_box.prop(self, "fast_game_playback")
        thickness_row = import_box.row()
        thickness_row.enabled = self.outline_mode != "OFF"
        thickness_row.prop(self, "outline_thickness")

        animation_box = layout.box()
        animation_box.label(text="Animation Import")
        animation_box.prop(self, "decoder_script")
        animation_box.prop(self, "camera_decoder_script")
        animation_box.prop(self, "keep_decode_json")
        animation_box.prop(self, "legacy_animation_export")

        port_box = layout.box()
        port_box.label(text="Port Export")
        port_box.prop(self, "port_script")
        port_box.prop(self, "config_dir")
        port_box.prop(self, "output_root")
        port_box.prop(self, "cache_dir")
        port_box.prop(self, "keep_temporary_files")


def matrix_to_flat_list(matrix) -> list[float]:
    return [float(matrix[row][column]) for row in range(4) for column in range(4)]


def armature_skeleton_info(armature) -> dict | None:
    if armature is None or armature.type != "ARMATURE":
        return None
    bones = list(armature.data.bones)
    if not bones:
        return None
    index_by_name = {bone.name: index for index, bone in enumerate(bones)}
    names = [bone.name for bone in bones]
    joint_count = len(bones)
    parent_indices = [
        index_by_name.get(bone.parent.name, joint_count) if bone.parent is not None else joint_count
        for bone in bones
    ]
    bind_matrices = [matrix_to_flat_list(bone.matrix_local) for bone in bones]
    inverse_bind_matrices = [matrix_to_flat_list(bone.matrix_local.inverted_safe()) for bone in bones]
    local_matrices = []
    local_scales = []
    local_rotations_xyzw = []
    local_translations = []
    for bone in bones:
        local_matrix = (
            bone.parent.matrix_local.inverted_safe() @ bone.matrix_local
            if bone.parent is not None
            else bone.matrix_local.copy()
        )
        local_matrices.append(matrix_to_flat_list(local_matrix))
        local_scale = local_matrix.to_scale()
        local_translation = local_matrix.to_translation()
        local_rotation = local_matrix.to_quaternion()
        local_scales.append([float(local_scale.x), float(local_scale.y), float(local_scale.z)])
        local_rotations_xyzw.append(
            [
                float(local_rotation.x),
                float(local_rotation.y),
                float(local_rotation.z),
                float(local_rotation.w),
            ]
        )
        local_translations.append(
            [
                float(local_translation.x),
                float(local_translation.y),
                float(local_translation.z),
            ]
        )
    return {
        "magic": "BLENDER_ARMATURE",
        "joint_count": joint_count,
        "table_count": 0,
        "section_offsets": [],
        "parent_indices": parent_indices,
        "names": names,
        "bind_matrices": bind_matrices,
        "inverse_bind_matrices": inverse_bind_matrices,
        "local_matrices": local_matrices,
        "local_scales": local_scales,
        "local_rotations_xyzw": local_rotations_xyzw,
        "local_translations": local_translations,
    }


def run_exporter(model_path: str, prefs: G4ImporterPreferences, target_armature=None) -> dict:
    python_path = Path(bpy.path.abspath(prefs.python_path or default_python()))
    probe_script = resolve_probe_script(prefs)
    export_dir = Path(bpy.path.abspath(prefs.export_dir))
    export_dir.mkdir(parents=True, exist_ok=True)

    command = [
        str(python_path),
        str(probe_script),
        "--export-model",
        "--json",
        "--native-mesh-only",
        "--output-dir",
        str(export_dir),
        model_path,
    ]
    env = exporter_environment(prefs, export_dir, Path(model_path))
    skeleton_override_path: Path | None = None
    skeleton_info = armature_skeleton_info(target_armature)
    if skeleton_info is not None:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".json",
            prefix="level5_g4_target_skeleton_",
            delete=False,
        ) as handle:
            json.dump(skeleton_info, handle, separators=(",", ":"))
            skeleton_override_path = Path(handle.name)
        env["LEVEL5_G4_TARGET_SKELETON"] = str(skeleton_override_path)
    try:
        completed = subprocess.run(command, capture_output=True, text=True, check=False, env=env)
    finally:
        if skeleton_override_path is not None:
            skeleton_override_path.unlink(missing_ok=True)
    if completed.returncode != 0:
        raise RuntimeError(
            "G4 exporter failed\n"
            f"Command: {' '.join(command)}\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )
    try:
        summaries = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Exporter did not return JSON:\n{completed.stdout}") from exc
    if not summaries:
        raise RuntimeError("Exporter returned no model summary")
    summary = summaries[0]
    report_path = Path(summary.get("report", ""))
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            report = {}
        for key in (
            "textures",
            "materials",
            "texture_variants",
            "material_records",
            "g4md_texture_hashes",
            "meshes",
            "native_mesh",
            "skeleton_source",
            "skeleton",
            "bone_orientation",
        ):
            if key in report:
                summary[key] = report[key]
    return summary


def matrix_from_flat(values: list[float]) -> Matrix:
    if len(values) != 16:
        return Matrix.Identity(4)
    return Matrix((values[0:4], values[4:8], values[8:12], values[12:16]))


def safe_custom_vertex_normals(flat_normals: list[float], vertex_count: int) -> list[Vector] | None:
    if vertex_count <= 0 or len(flat_normals) < vertex_count * 3:
        return None
    normals = []
    for index in range(vertex_count):
        offset = index * 3
        values = flat_normals[offset : offset + 3]
        if len(values) != 3 or not all(math.isfinite(float(value)) for value in values):
            return None
        normal = Vector(values)
        if normal.length <= 1e-8:
            return None
        normals.append(normal.normalized())
    return normals


def apply_custom_vertex_normals(mesh, flat_normals: list[float], vertex_count: int) -> bool:
    normals = safe_custom_vertex_normals(flat_normals, vertex_count)
    if normals is None or not mesh.polygons or not mesh.loops:
        return False
    if any(polygon.loop_total < 3 or polygon.area <= 1e-12 for polygon in mesh.polygons):
        return False
    for loop in mesh.loops:
        if loop.vertex_index < 0 or loop.vertex_index >= len(normals):
            return False
    for polygon in mesh.polygons:
        polygon.use_smooth = True
    if hasattr(mesh, "normals_split_custom_set"):
        mesh.normals_split_custom_set([normals[loop.vertex_index] for loop in mesh.loops])
        return True
    if hasattr(mesh, "normals_split_custom_set_from_vertices"):
        mesh.normals_split_custom_set_from_vertices(normals)
        return True
    return False


def create_native_g4_armature(skeleton):
    names = skeleton.get("names") or []
    parents = skeleton.get("parent_indices") or []
    bind_matrices = skeleton.get("bind_matrices") or []
    if not names or len(bind_matrices) < len(names):
        raise ValueError("Original skeleton has incomplete bind matrices")
    conversion = blender_from_g4_matrix()
    armature_data = bpy.data.armatures.new("skeleton_root")
    armature = bpy.data.objects.new("skeleton_root", armature_data)
    bpy.context.collection.objects.link(armature)
    armature.matrix_world = conversion
    bpy.context.view_layer.objects.active = armature
    armature.select_set(True)
    try:
        bpy.ops.object.mode_set(mode="EDIT")
        global_matrices = [matrix_from_flat(values) for values in bind_matrices[: len(names)]]
        edit_bones = []
        for index, name in enumerate(names):
            bone = armature_data.edit_bones.new(name or f"joint_{index:03d}")
            matrix = global_matrices[index] if index < len(global_matrices) else Matrix.Identity(4)
            bone.matrix = matrix
            child_index = next(
                (child for child, parent in enumerate(parents) if parent == index and child < len(global_matrices)),
                None,
            )
            if child_index is not None:
                length = (global_matrices[child_index].translation - matrix.translation).length
            else:
                length = 0.02
            bone.length = max(length, 0.005)
            edit_bones.append(bone)
        for index, bone in enumerate(edit_bones):
            parent = parents[index] if index < len(parents) else len(edit_bones)
            if 0 <= parent < len(edit_bones) and parent != index:
                bone.parent = edit_bones[parent]
        bpy.ops.object.mode_set(mode="OBJECT")
        for name, matrix in zip(names, bind_matrices):
            armature_data.bones[name]['g4_bind_matrix'] = matrix
    except Exception:
        if armature.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        bpy.data.objects.remove(armature, do_unlink=True)
        bpy.data.armatures.remove(armature_data)
        raise
    return armature


def validate_native_skin_bindings(meshes: list[dict], names: list[str], target_names: set[str]) -> None:
    for mesh in meshes:
        indices = mesh.get("indices") or []
        faces = [indices[index:index + 3] for index in range(0, len(indices) - 2, 3)]
        used = {index for face in faces if len(set(face)) == 3 for index in face}
        if not used:
            continue
        mesh_name = mesh.get("name", "mesh")
        influences = mesh.get("skin_influences") or []
        palette = mesh.get("joint_palette") or []
        palette_base = int(mesh.get("palette_base") or 0)
        required: set[int] = set()
        vertex_count = len(mesh.get("positions") or []) // 3
        rigid_joint = mesh.get("rigid_joint")
        if rigid_joint is not None:
            required.add(rigid_joint)
        for vertex in used:
            if not 0 <= vertex < vertex_count:
                raise ValueError(f"Mesh '{mesh_name}' has an out-of-range triangle index")
            if vertex >= len(influences):
                continue
            for local_index, weight in influences[vertex]:
                if not math.isfinite(weight) or not 0.0 <= weight <= 1.0:
                    raise ValueError(f"Mesh '{mesh_name}' has an invalid skin weight at vertex {vertex}")
                if weight <= 0.0:
                    continue
                if local_index < 0 or (palette and local_index >= len(palette)):
                    raise ValueError(f"Mesh '{mesh_name}' references invalid skin palette slot {local_index}")
                required.add(palette[local_index] if palette else palette_base + local_index)
        for index in sorted(required):
            if not 0 <= index < len(names):
                raise ValueError(
                    f"Mesh '{mesh_name}' has an unresolved skin joint ({index}). "
                    "Import it with a skeleton that contains its original weighted bones."
                )
            name = names[index] or f"joint_{index:03d}"
            if name not in target_names:
                raise ValueError(
                    f"Mesh '{mesh_name}' needs bone '{name}', which is absent from the selected rig. "
                    "Select the matching rig or import the character with its own skeleton."
                )


def import_native_g4_mesh(native_path: Path, custom_normals: bool = True, target_armature=None) -> set[str]:
    payload = json.loads(native_path.read_text(encoding="utf-8"))
    if payload.get("format") != "level5-g4-native-mesh" or payload.get("version") != 1:
        raise RuntimeError(f"Unsupported native G4 mesh payload: {native_path}")

    imported: set[str] = set()
    skeleton = payload.get("skeleton") or {}
    names = skeleton.get("names") or []
    bind_matrices = skeleton.get("bind_matrices") or []
    armature = target_armature if target_armature is not None and target_armature.type == "ARMATURE" else None
    if armature is not None and not names:
        names = [bone.name for bone in armature.data.bones]
    if names:
        target_names = (
            set(armature.data.bones.keys()) if armature is not None
            else {name or f"joint_{index:03d}" for index, name in enumerate(names)}
        )
        validate_native_skin_bindings(payload.get("meshes", []), names, target_names)
    source_model = str(payload.get("source") or native_path)
    if armature is None and names and bind_matrices:
        armature = create_native_g4_armature(skeleton)
        if payload.get("skeleton_source"):
            armature["g4_export_skeleton_source"] = payload["skeleton_source"]
        armature.name = Path(source_model).stem
        armature.data.name = armature.name
        imported.add(armature.name)

    materials: dict[str, bpy.types.Material] = {}
    for material_name in payload.get("materials", {}):
        existing = bpy.data.materials.get(material_name)
        if existing is not None and existing.users == 0:
            bpy.data.materials.remove(existing)
        # A material is mutable (its nodes are rebuilt while textures are
        # resolved), so every native import needs an isolated instance even
        # when it comes from the same G4MD.
        material = bpy.data.materials.new(material_name)
        material["g4_source_model"] = source_model
        materials[material_name] = material

    for mesh_payload in payload.get("meshes", []):
        indices = mesh_payload.get("indices") or []
        faces = [indices[index:index + 3] for index in range(0, len(indices) - 2, 3)]
        faces = [face for face in faces if len(set(face)) == 3]
        if not faces:
            continue
        used = sorted({index for face in faces for index in face})
        vertex_count = len(mesh_payload.get("positions") or []) // 3
        if used[0] < 0 or used[-1] >= vertex_count:
            raise RuntimeError("Native mesh contains an out-of-range triangle index")
        if len(used) != vertex_count:
            mesh_payload = dict(mesh_payload)
            remap = {old: new for new, old in enumerate(used)}
            for key, stride in [("positions", 3), ("normals", 3), ("vertex_colors", 4), ("vertex_colors1", 4),
                                *(("texcoords" + (str(channel) if channel else ""), 2) for channel in range(6))]:
                values = mesh_payload.get(key) or []
                if len(values) == vertex_count * stride:
                    mesh_payload[key] = [value for index in used for value in values[index * stride:(index + 1) * stride]]
            influences = mesh_payload.get("skin_influences") or []
            if len(influences) == vertex_count:
                mesh_payload["skin_influences"] = [influences[index] for index in used]
            faces = [[remap[index] for index in face] for face in faces]
        mesh_payload = {**mesh_payload, "indices": [index for face in faces for index in face]}
        name = mesh_payload.get("name") or "G4 Mesh"
        flat_positions = mesh_payload.get("positions") or []
        positions = [
            Vector(flat_positions[index : index + 3])
            for index in range(0, len(flat_positions) - 2, 3)
        ]
        indices = mesh_payload.get("indices") or []
        faces = [tuple(indices[index : index + 3]) for index in range(0, len(indices) - 2, 3)]
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata(positions, [], faces)
        mesh.update()

        flat_uvs = mesh_payload.get("texcoords") or []
        if len(flat_uvs) >= len(positions) * 2:
            uv_layer = mesh.uv_layers.new(name="UVMap")
            for loop in mesh.loops:
                offset = loop.vertex_index * 2
                uv_layer.data[loop.index].uv = flat_uvs[offset : offset + 2]

        flat_colors = mesh_payload.get("vertex_colors") or []
        for channel in (1, 2, 3, 4, 5):
            flat_uvs_extra = mesh_payload.get(f"texcoords{channel}") or []
            if len(flat_uvs_extra) >= len(positions) * 2:
                uv_layer = mesh.uv_layers.new(name=f"UVMap{channel}")
                for loop in mesh.loops:
                    offset = loop.vertex_index * 2
                    uv_layer.data[loop.index].uv = flat_uvs_extra[offset : offset + 2]
        if len(flat_colors) >= len(positions) * 4:
            colors = mesh.color_attributes.new(
                name="G4 Outline Parameters", type="BYTE_COLOR", domain="CORNER"
            )
            for loop in mesh.loops:
                offset = loop.vertex_index * 4
                colors.data[loop.index].color = flat_colors[offset : offset + 4]

        flat_colors1 = mesh_payload.get("vertex_colors1") or []
        if len(flat_colors1) == len(positions) * 4:
            colors1 = mesh.color_attributes.new(
                name="G4 Particle Color", type="FLOAT_COLOR", domain="CORNER"
            )
            for loop in mesh.loops:
                offset = loop.vertex_index * 4
                colors1.data[loop.index].color = flat_colors1[offset:offset+4]
            if len(flat_colors) == len(positions) * 4:
                controls = mesh.color_attributes.new(
                    name="G4 Particle Control", type="FLOAT_COLOR", domain="CORNER"
                )
                for loop in mesh.loops:
                    offset = loop.vertex_index * 4
                    controls.data[loop.index].color = flat_colors[offset:offset + 4]
            mesh.color_attributes.active_color = mesh.color_attributes.get("G4 Outline Parameters") or colors1

        if flat_colors and not flat_colors1:
            g4_port_addon.import_native_outline_marks(mesh)

        if custom_normals:
            apply_custom_vertex_normals(mesh, mesh_payload.get("normals") or [], len(positions))

        obj = bpy.data.objects.new(name, mesh)
        bpy.context.collection.objects.link(obj)
        imported.add(obj.name)
        material_name = mesh_payload.get("material")
        if material_name in materials:
            mesh.materials.append(materials[material_name])

        if armature is not None:
            rigid_joint = mesh_payload.get('rigid_joint')
            if rigid_joint is not None:
                bone_name = names[rigid_joint]
                mesh.transform(matrix_from_flat(bind_matrices[rigid_joint]))
                group = obj.vertex_groups.new(name=bone_name)
                group.add(list(range(len(positions))), 1.0, 'REPLACE')
            palette = mesh_payload.get("joint_palette") or []
            palette_base = int(mesh_payload.get("palette_base") or 0)
            influences = mesh_payload.get("skin_influences") or []
            groups: dict[int, bpy.types.VertexGroup] = {}
            for vertex_index, vertex_influences in enumerate(influences[: len(positions)]):
                weights: dict[int, float] = {}
                for local_index, weight in vertex_influences:
                    if weight <= 0.0:
                        continue
                    global_index = palette[local_index] if palette else palette_base + local_index
                    weights[global_index] = weights.get(global_index, 0.0) + float(weight)
                for global_index, weight in weights.items():
                    group = groups.get(global_index)
                    if group is None:
                        group = obj.vertex_groups.new(name=names[global_index] or f"joint_{global_index:03d}")
                        groups[global_index] = group
                    group.add([vertex_index], min(weight, 1.0), "REPLACE")
            modifier = obj.modifiers.new(name="Armature", type="ARMATURE")
            modifier.object = armature
            obj.parent = armature

    return imported


def blender_base_name(name: str) -> str:
    return re.sub(r"\.\d{3}$", "", name)


def material_image_paths(material) -> set[str]:
    tree = material.node_tree
    if tree is None:
        return set()
    paths = set()
    for node in tree.nodes:
        if node.type == "TEX_IMAGE" and node.image is not None and node.image.filepath:
            paths.add(str(Path(bpy.path.abspath(node.image.filepath)).resolve()))
    return paths


def materials_are_compatible(left, right) -> bool:
    left_source = left.get("g4_source_model")
    right_source = right.get("g4_source_model")
    if left_source and right_source and left_source != right_source:
        return False
    left_paths = material_image_paths(left)
    right_paths = material_image_paths(right)
    return not left_paths or not right_paths or bool(left_paths & right_paths)


def collapse_duplicate_materials(imported_names: set[str]) -> None:
    for object_name in imported_names:
        obj = bpy.data.objects.get(object_name)
        if obj is None:
            continue
        for slot in obj.material_slots:
            material = slot.material
            if material is None:
                continue
            # Native imports deliberately receive their own material instance.
            # Reusing a same-named material from an earlier import makes the
            # second character inherit a node tree whose texture paths may
            # already have been packed or cleaned up.
            if material.get("g4_source_model"):
                continue
            base_name = blender_base_name(material.name)
            if base_name == material.name:
                continue
            target = bpy.data.materials.get(base_name)
            if target is None or target == material or not materials_are_compatible(material, target):
                continue
            slot.material = target
            if material.users == 0:
                bpy.data.materials.remove(material)


def mark_native_roundtrip_objects(imported_names: set[str], source_path: Path) -> None:
    source = str(source_path.resolve())
    for object_name in imported_names:
        obj = bpy.data.objects.get(object_name)
        if obj is None or obj.type != "MESH":
            continue
        obj["g4_native_model_source"] = source
        obj["g4_native_roundtrip_signature"] = native_mesh_signature(obj)
        obj["g4_native_roundtrip_signature_version"] = NATIVE_ROUNDTRIP_SIGNATURE_VERSION


def global_orientation_matrices(names: list[str], parents: list[int], rotations: list[list[float]]) -> list[Matrix]:
    local_matrices = []
    for rotation in rotations:
        if len(rotation) != 4:
            local_matrices.append(Matrix.Identity(4))
            continue
        x, y, z, w = rotation
        local_matrices.append(Quaternion((w, x, y, z)).to_matrix().to_4x4())

    global_matrices: list[Matrix] = [Matrix.Identity(4) for _ in names]
    for index, local_matrix in enumerate(local_matrices[: len(names)]):
        parent = parents[index] if index < len(parents) else len(names)
        if 0 <= parent < index:
            global_matrices[index] = global_matrices[parent] @ local_matrix
        else:
            global_matrices[index] = local_matrix
    return global_matrices


def imported_armatures(imported_names: set[str]) -> list[bpy.types.Object]:
    armatures = []
    for item in imported_names:
        obj = item if hasattr(item, "type") else bpy.data.objects.get(item)
        if obj is not None and obj.type == "ARMATURE":
            armatures.append(obj)
    return armatures


def apply_g4_bone_orientation(imported_names: set[str], summary: dict, enabled: bool) -> dict:
    orientation = summary.get("bone_orientation")
    if not enabled or not isinstance(orientation, dict):
        return {"enabled": bool(enabled), "applied": 0, "missing": 0}

    names = orientation.get("names") or []
    parents = orientation.get("parent_indices") or []
    rotations = orientation.get("local_rotations_xyzw") or []
    if not names or not rotations:
        return {"enabled": bool(enabled), "applied": 0, "missing": len(names)}

    matrices = global_orientation_matrices(names, parents, rotations)
    result = {"enabled": True, "applied": 0, "missing": 0, "armatures": []}
    previous_active = bpy.context.view_layer.objects.active
    previous_mode = bpy.context.object.mode if bpy.context.object is not None else "OBJECT"
    if previous_mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")

    try:
        for armature in imported_armatures(imported_names):
            result["armatures"].append(armature.name)
            bpy.context.view_layer.objects.active = armature
            armature.select_set(True)
            bpy.ops.object.mode_set(mode="EDIT")
            name_to_index = {name: index for index, name in enumerate(names)}
            child_indices: dict[int, list[int]] = {index: [] for index in range(len(names))}
            for index, parent in enumerate(parents):
                if 0 <= parent < len(names):
                    child_indices.setdefault(parent, []).append(index)

            original_heads = {
                bone_name: edit_bone.head.copy()
                for bone_name, edit_bone in armature.data.edit_bones.items()
            }
            original_tails = {
                bone_name: edit_bone.tail.copy()
                for bone_name, edit_bone in armature.data.edit_bones.items()
            }
            directions: dict[int, Vector] = {}

            for index, bone_name in enumerate(names):
                head = original_heads.get(bone_name)
                if head is None:
                    continue
                candidates = []
                for child_index in child_indices.get(index, []):
                    if child_index >= len(names):
                        continue
                    child_head = original_heads.get(names[child_index])
                    if child_head is None:
                        continue
                    delta = child_head - head
                    if delta.length > 1e-6:
                        candidates.append(delta)
                if candidates:
                    directions[index] = max(candidates, key=lambda item: item.length).normalized()

            for index, bone_name in enumerate(names):
                edit_bone = armature.data.edit_bones.get(bone_name)
                if edit_bone is None or index >= len(matrices):
                    result["missing"] += 1
                    continue
                length = max(edit_bone.length, 0.004)
                head = edit_bone.head.copy()
                rotation = matrices[index].to_3x3().normalized()
                parent = parents[index] if index < len(parents) else len(names)
                if index in directions:
                    y_axis = directions[index]
                elif 0 <= parent < len(names) and parent in directions:
                    y_axis = directions[parent]
                else:
                    original_tail = original_tails.get(bone_name)
                    fallback = (original_tail - head) if original_tail is not None else Vector()
                    y_axis = fallback.normalized() if fallback.length > 1e-6 else (rotation @ Vector((0.0, 1.0, 0.0))).normalized()
                z_axis = (rotation @ Vector((0.0, 0.0, 1.0))).normalized()
                edit_bone.tail = head + y_axis * length
                edit_bone.align_roll(z_axis)
                result["applied"] += 1
            bpy.ops.object.mode_set(mode="OBJECT")
            for index, bone_name in enumerate(names):
                bone = armature.data.bones.get(bone_name)
                if bone is not None and index < len(rotations):
                    bone["g4_rest_rotation_xyzw"] = rotations[index]
    finally:
        if bpy.context.object is not None and bpy.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        if previous_active is not None:
            bpy.context.view_layer.objects.active = previous_active
        if previous_active is not None and previous_mode != "OBJECT":
            try:
                bpy.ops.object.mode_set(mode=previous_mode)
            except RuntimeError:
                pass
    return result


def compact_skeleton_summary(summary: dict) -> None:
    skeleton = summary.get("skeleton")
    if not isinstance(skeleton, dict):
        return
    for key in ("names", "parent_indices", "bind_matrices", "local_matrices"):
        skeleton.pop(key, None)


def make_report_text(summary: dict) -> None:
    model_name = Path(summary.get("resolved_model", "g4_model")).stem
    text = bpy.data.texts.new(f"G4 Import Report - {model_name}")
    text.write(json.dumps(summary, indent=2))


def make_debug_text(summary: dict, lines: list[str]) -> None:
    model_name = Path(summary.get("resolved_model", "g4_model")).stem
    text = bpy.data.texts.new(f"G4 Import Debug - {model_name}")
    text.write("\n".join(lines) + "\n")


def append_import_trace(stage: str, **values) -> None:
    fields = " ".join(f"{name}={value}" for name, value in values.items())
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {stage} {fields}\n"
    log_dir = Path(bpy.utils.user_resource("CONFIG", path="level5_g4", create=True))
    log_path = log_dir / "import_trace.log"
    try:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def append_import_log(message: str) -> None:
    """Append a human-readable model import message to the shared trace."""
    append_import_trace("runtime", message=message.rstrip())


def defer_import_call(callback, label: str = "Deferred Blender operation") -> None:
    """Run a UI callback after Blender returns to its event loop."""
    append_import_log(f"deferred scheduled: {label}")

    def run():
        try:
            append_import_log(f"deferred running: {label}")
            callback()
            append_import_log(f"deferred finished: {label}")
        except Exception:
            error = f"[{label}]\n{traceback.format_exc()}"
            text = bpy.data.texts.get("G4 Deferred Call Errors")
            if text is None:
                text = bpy.data.texts.new("G4 Deferred Call Errors")
            text.write(error.rstrip() + "\n\n")
            append_import_log(error)
            print(error)
        return None

    bpy.app.timers.register(run, first_interval=0.01)


def write_debug_log(summary: dict, lines: list[str]) -> None:
    source = summary.get("native_mesh") or summary.get("dae")
    if not source:
        return
    log_path = Path(source).with_suffix(".g4_import_debug.log")
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    summary["debug_log"] = str(log_path)


def image_paths() -> set[str]:
    return {str(Path(bpy.path.abspath(image.filepath)).resolve()) for image in bpy.data.images if image.filepath}


def strip_texture_variant(name: str) -> str:
    lower = name.lower()
    lower = lower.removesuffix(".dds")
    lower = lower.removesuffix(".nxtch")
    lower = lower.removesuffix(".bin")
    return lower.rsplit(".", 1)[0] if "." in lower else lower


def texture_role(path: Path) -> str:
    return character_texture_role(path)


def texture_base_key(path: Path) -> str:
    return character_texture_base_key(path)


def texture_base_keys(path: Path) -> list[str]:
    key = texture_base_key(path)
    keys = [key]
    if texture_role(path) == "alpha_red" and key and not key.endswith("_a"):
        keys.append(f"{key}_a")
    if key.endswith("_a"):
        keys.append(key[:-2])

    unique = []
    seen = set()
    for item in keys:
        if item and item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def normalized_material_key(name: str) -> str:
    key = blender_base_name(name).lower()
    key = key[:-1] if key.endswith("m") else key
    key = key.strip("_")
    return key


def material_variant_keys(material_name: str, diffuse_path: Path | None = None) -> list[str]:
    keys = []
    if diffuse_path is not None:
        keys.extend(texture_base_keys(diffuse_path))

    key = normalized_material_key(material_name)
    if key:
        keys.append(key)
        keys.append(re.sub(r"_of$", "", key).strip("_"))
        keys.append(re.sub(r"_of_", "_", key).strip("_"))
        keys.append(re.sub(r"_of.*$", "", key).strip("_"))
        if "_a_of" in key:
            keys.append(key.replace("_a_of", "_a").strip("_"))
        if key.endswith("_a"):
            keys.append(key[:-2])

    unique = []
    seen = set()
    for item in keys:
        if item and item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def load_image(path: Path):
    resolved = path.resolve()
    for image in bpy.data.images:
        if image.filepath and Path(bpy.path.abspath(image.filepath)).resolve() == resolved:
            return image
    if not path.exists():
        return None
    try:
        return bpy.data.images.load(str(path), check_existing=True)
    except RuntimeError:
        return None


def principled_node(nodes):
    for node in nodes:
        if node.type == "BSDF_PRINCIPLED":
            return node
    return None


def node_input(node, *names: str):
    for name in names:
        socket = node.inputs.get(name)
        if socket is not None:
            return socket
    return None


def image_texture_node(nodes, image):
    for node in nodes:
        if node.type == "TEX_IMAGE" and node.image == image:
            return node
    node = nodes.new(type="ShaderNodeTexImage")
    node.image = image
    return node


def material_uses_image(material, path: Path) -> bool:
    tree = material.node_tree
    if tree is None:
        return False
    expected = path.resolve()
    for node in tree.nodes:
        if node.type != "TEX_IMAGE" or node.image is None or not node.image.filepath:
            continue
        if Path(bpy.path.abspath(node.image.filepath)).resolve() == expected:
            return True
    return False


def find_material(name: str, diffuse_path: Path | None = None, candidates=None):
    materials = list(candidates) if candidates is not None else list(bpy.data.materials)
    named = [
        material for material in materials
        if material.name == name or material.name.startswith(f"{name}.")
    ]
    if diffuse_path is not None:
        for material in reversed(named):
            if material_uses_image(material, diffuse_path):
                return material
    if named:
        return named[-1]
    if diffuse_path is not None:
        for material in materials:
            if material_uses_image(material, diffuse_path):
                return material
    return None


def first_variant_path(variants: dict[str, list[str] | str | Path], *roles: str) -> Path | None:
    for role in roles:
        value = variants.get(role)
        if not value:
            continue
        if isinstance(value, list):
            return Path(value[0]) if value else None
        return Path(value)
    return None


def variants_from_report(
    summary: dict, material_name: str, diffuse_path: Path, fallback: dict[str, Path]
) -> dict[str, list[str] | str | Path]:
    report_variants = summary.get("texture_variants") or {}
    merged: dict[str, list[str] | str | Path] = {}
    for key in material_variant_keys(material_name, diffuse_path):
        roles = report_variants.get(key)
        if roles:
            merged.update(roles)
    for role, path in fallback.items():
        merged.setdefault(role, path)
    return merged


def clear_input_links(links, socket) -> None:
    for link in list(socket.links):
        links.remove(link)


def link_to_input(links, output, input_socket) -> None:
    if input_socket is None:
        return
    clear_input_links(links, input_socket)
    links.new(output, input_socket)


def set_transparent_material(material) -> None:
    material.blend_method = "BLEND"
    material.use_screen_refraction = False
    material.show_transparent_back = True


def set_alpha_clip_material(material, threshold: float = 0.35) -> None:
    material.blend_method = "CLIP"
    material.alpha_threshold = threshold
    material.show_transparent_back = False


def base_color_texture_node(material, principled):
    base_input = node_input(principled, "Base Color")
    if base_input is None:
        return None
    for link in base_input.links:
        node = link.from_node
        if node.type == "TEX_IMAGE" and node.image is not None:
            return node

    tree = material.node_tree
    if tree is None:
        return None
    image_nodes = [node for node in tree.nodes if node.type == "TEX_IMAGE" and node.image is not None]
    if len(image_nodes) == 1:
        return image_nodes[0]
    return None


def connect_base_texture_alpha(material, principled) -> bool:
    tree = material.node_tree
    if tree is None:
        return False
    alpha_input = node_input(principled, "Alpha")
    if alpha_input is None:
        return False
    node = base_color_texture_node(material, principled)
    if node is None:
        return False
    alpha_output = node.outputs.get("Alpha")
    if alpha_output is None:
        return False
    link_to_input(tree.links, alpha_output, alpha_input)
    set_transparent_material(material)
    return True


def material_base_image_path(material) -> Path | None:
    tree = material.node_tree
    if tree is None:
        return None
    principled = principled_node(tree.nodes)
    if principled is None:
        return None
    node = base_color_texture_node(material, principled)
    if node is None or node.image is None or not node.image.filepath:
        return None
    return Path(bpy.path.abspath(node.image.filepath)).resolve()


def name_implies_alpha(material_name: str, diffuse_path: Path) -> bool:
    text = f"{material_name}_{diffuse_path.stem}".lower()
    return (
        "_a_" in text
        or text.endswith("_a")
        or "_a." in text
        or "_of_" in text
        or "_of" in text
        or "alpha" in text
    )


def map_surface_kind(material_name: str, diffuse_path: Path | None = None) -> str | None:
    text = material_name.lower()
    if diffuse_path is not None:
        text += f"_{diffuse_path.stem.lower()}"
    if "grass" in text and any(token in text for token in ("ground", "soil", "road", "sand")):
        return "terrain_mix"
    if "grass" in text:
        return "grass"
    if "water" in text:
        return "water"
    if "map_pbr" in text or "map/" in text:
        return "map_pbr"
    return None


def configure_victory_road_map_surface(material, principled, diffuse_path: Path, variants: dict, debug: list[str] | None = None) -> None:
    kind = map_surface_kind(material.name, diffuse_path)
    profile = classify_map_surface(material.name, diffuse_path)
    material["g4_map_surface_profile"] = profile.kind.value
    material["g4_map_surface_fidelity"] = profile.fidelity.value
    material["g4_map_surface_evidence"] = ";".join(profile.evidence_names)
    if kind is None:
        return
    material["g4_map_shader"] = kind
    roughness = node_input(principled, "Roughness")
    alpha = node_input(principled, "Alpha")
    if kind == "grass":
        if roughness is not None:
            roughness.default_value = 0.82
        if texture_role(diffuse_path) == "transparent_base" and alpha is not None:
            connect_base_texture_alpha(material, principled)
            set_alpha_clip_material(material)
        material["g4_victory_road_grass"] = True
    elif kind == "water":
        if roughness is not None:
            roughness.default_value = 0.18
        if alpha is not None:
            alpha.default_value = 0.62
            set_transparent_material(material)
        material["g4_victory_road_water"] = True
    elif kind == "terrain_mix":
        if roughness is not None:
            roughness.default_value = 0.78
        material["g4_victory_road_terrain_mix"] = True
    elif kind == "map_pbr":
        material["g4_victory_road_map_pbr"] = True
    if debug is not None:
        debug.append(f"[map-surface] {material.name}: configured {kind} surface")


def apply_native_map_materials(imported_names: set[str], summary: dict, source: Path, debug: list[str]) -> set[str]:
    from .shading.map_surfaces import native_map_material
    records = {blender_base_name(record.get("name") or ""): record for record in summary.get("material_records", [])}
    objects = [obj for name in imported_names if (obj := bpy.data.objects.get(name)) is not None and obj.type == "MESH"]
    is_map = "map" in {part.casefold() for part in source.parts}
    owners_by_material = {}
    for obj in objects:
        for slot in obj.material_slots:
            if slot.material is not None:
                owners_by_material.setdefault(slot.material, set()).add(obj)

    map_objects = set()
    for material, owners in owners_by_material.items():
        record = records.get(blender_base_name(material.name))
        profile = native_map_material(record) if record else None
        if not is_map and profile is None:
            continue
        material["g4_map_source"] = True
        map_objects.update(owner.name for owner in owners)
        if material.get("g4_map_native_shader"):
            continue
        vertex_layer = "G4 Outline Parameters" if all(
            "G4 Outline Parameters" in owner.data.color_attributes
            for owner in owners
        ) else None
        complete_uvs = not (profile and profile.grass) or all("UVMap1" in owner.data.uv_layers for owner in owners)
        if profile and complete_uvs and build_native_map_material(material, profile, vertex_layer):
            debug.append(f"[map] {material.name}: {profile.family}, textures={len(profile.textures)}, nodes={len(material.node_tree.nodes)}")
        else:
            material["g4_map_surface_fidelity"] = "incomplete"
            material["g4_map_surface_evidence"] = "Unsupported native family, texture or UV contract; ordinary material retained"
            debug.append(f"[map] {material.name}: ordinary fallback; shader={record and record.get('shader_hash')}")
    return map_objects


def build_texture_index(paths: list[Path]) -> dict[str, dict[str, Path]]:
    by_key: dict[str, dict[str, Path]] = {}
    for texture in paths:
        for key in texture_base_keys(texture):
            by_key.setdefault(key, {})[texture_role(texture)] = texture
    return by_key


def all_available_texture_paths(summary: dict) -> list[Path]:
    paths = [Path(path) for path in summary.get("textures", [])]
    for path in list(paths):
        parent = path.parent
        if parent.exists():
            paths.extend(sorted(parent.glob("*.dds")))
    unique = []
    seen = set()
    for path in paths:
        resolved = path.resolve()
        if resolved in seen or not resolved.exists():
            continue
        seen.add(resolved)
        unique.append(resolved)
    return unique


def material_variants_from_index(material_name: str, base_path: Path, by_key: dict[str, dict[str, Path]]) -> dict[str, Path]:
    variants: dict[str, Path] = {}
    for key in material_variant_keys(material_name, base_path):
        variants.update(by_key.get(key, {}))
    return variants


def connect_alpha_mask(material, principled, mask_path: Path, debug: list[str] | None = None) -> bool:
    image = load_image(mask_path)
    alpha_input = node_input(principled, "Alpha")
    if image is None or alpha_input is None or material.node_tree is None:
        if debug is not None:
            debug.append(
                f"[connect] {material.name}: failed alpha mask {mask_path.name} "
                f"image={image is not None} input={alpha_input is not None} tree={material.node_tree is not None}"
            )
        return False
    image.colorspace_settings.name = "Non-Color"
    tex = image_texture_node(material.node_tree.nodes, image)
    sep = material.node_tree.nodes.new(type="ShaderNodeSeparateColor")
    material.node_tree.links.new(tex.outputs["Color"], sep.inputs["Color"])
    link_to_input(material.node_tree.links, sep.outputs["Red"], alpha_input)
    set_transparent_material(material)
    if debug is not None:
        debug.append(f"[connect] {material.name}: linked alpha mask {mask_path.name}")
    return True


def connect_normal_map(material, principled, normal_path: Path, debug: list[str] | None = None) -> bool:
    image = load_image(normal_path)
    normal_input = node_input(principled, "Normal")
    if image is None or normal_input is None or material.node_tree is None:
        if debug is not None:
            debug.append(
                f"[connect] {material.name}: failed normal {normal_path.name} "
                f"image={image is not None} input={normal_input is not None} tree={material.node_tree is not None}"
            )
        return False
    image.colorspace_settings.name = "Non-Color"
    tex = image_texture_node(material.node_tree.nodes, image)
    normal = material.node_tree.nodes.new(type="ShaderNodeNormalMap")
    material.node_tree.links.new(tex.outputs["Color"], normal.inputs["Color"])
    link_to_input(material.node_tree.links, normal.outputs["Normal"], normal_input)
    if debug is not None:
        debug.append(f"[connect] {material.name}: linked normal {normal_path.name}")
    return True


def apply_level5_toon_shader(
    material,
    base_path: Path,
    variants: dict[str, Path],
    debug: list[str] | None = None,
) -> bool:
    base_image = load_image(base_path)
    if base_image is None or material.node_tree is None:
        return False
    tree = material.node_tree
    nodes = tree.nodes
    links = tree.links
    nodes.clear()

    output = nodes.new("ShaderNodeOutputMaterial")
    output.location = (1040, 120)
    base = nodes.new("ShaderNodeTexImage")
    base.name = "G4 Base"
    base.label = base_path.name
    base.image = base_image
    base.interpolation = "Linear"
    base.location = (-980, 280)

    saturation = nodes.new("ShaderNodeHueSaturation")
    saturation.name = "G4 Saturation"
    saturation.location = (-760, 280)
    # Captured base textures are UNORM, not SRGB. Work in that RGB domain,
    # then convert the completed color back to Blender's linear emission.
    saturation.inputs["Saturation"].default_value = 1.0
    saturation.inputs["Value"].default_value = 1.0
    links.new(color_transfer(nodes, links, base.outputs["Color"], encode=True, approximate=True), saturation.inputs["Color"])
    base_color = saturation.outputs["Color"]

    surface_normal = None
    normal_path = first_variant_path(variants, "normal")
    if normal_path is not None:
        image = load_image(normal_path)
        if image is not None:
            normal_encoding = character_normal_encoding(normal_path)
            normal_is_rgb = normal_encoding == "rgb_nml"
            image.colorspace_settings.name = "Non-Color"
            normal_texture = nodes.new("ShaderNodeTexImage")
            normal_texture.name = "G4 Normal"
            normal_texture.image = image
            normal_texture.location = (-980, -160)
            normal_channels = nodes.new("ShaderNodeSeparateColor")
            normal_channels.name = "G4 DXT5nm Channels"
            normal_channels.location = (-800, -160)
            links.new(normal_texture.outputs["Color"], normal_channels.inputs["Color"])
            normal_xy = nodes.new("ShaderNodeCombineXYZ")
            normal_xy.name = "G4 Normal XY"
            normal_xy.location = (-620, -160)
            normal_source = normal_channels.outputs["Red"] if normal_is_rgb else normal_texture.outputs["Alpha"]
            links.new(normal_source, normal_xy.inputs["X"])
            links.new(normal_channels.outputs["Green"], normal_xy.inputs["Y"])
            signed_xy = nodes.new("ShaderNodeVectorMath")
            signed_xy.operation = "MULTIPLY_ADD"
            signed_xy.location = (-440, -160)
            signed_xy.inputs[1].default_value = (2.0, 2.0, 0.0)
            signed_xy.inputs[2].default_value = (-1.0, -1.0, 0.0)
            links.new(normal_xy.outputs[0], signed_xy.inputs[0])
            length_squared = nodes.new("ShaderNodeVectorMath")
            length_squared.operation = "DOT_PRODUCT"
            length_squared.location = (-260, -160)
            links.new(signed_xy.outputs[0], length_squared.inputs[0])
            links.new(signed_xy.outputs[0], length_squared.inputs[1])
            normal_z2 = nodes.new("ShaderNodeMath")
            normal_z2.operation = "SUBTRACT"
            normal_z2.inputs[0].default_value = 1.0
            normal_z2.use_clamp = True
            normal_z2.location = (-80, -160)
            links.new(length_squared.outputs["Value"], normal_z2.inputs[1])
            normal_z = nodes.new("ShaderNodeMath")
            normal_z.operation = "SQRT"
            normal_z.location = (100, -160)
            links.new(normal_z2.outputs[0], normal_z.inputs[0])
            encoded_z = nodes.new("ShaderNodeMath")
            encoded_z.operation = "MULTIPLY_ADD"
            encoded_z.location = (280, -160)
            encoded_z.inputs[1].default_value = 0.5
            encoded_z.inputs[2].default_value = 0.5
            links.new(normal_z.outputs[0], encoded_z.inputs[0])
            packed_normal = nodes.new("ShaderNodeCombineColor")
            packed_normal.name = "G4 Reconstructed Normal"
            packed_normal.location = (460, -160)
            links.new(normal_source, packed_normal.inputs["Red"])
            links.new(normal_channels.outputs["Green"], packed_normal.inputs["Green"])
            links.new(encoded_z.outputs[0], packed_normal.inputs["Blue"])
            normal_map = nodes.new("ShaderNodeNormalMap")
            normal_map.name = "G4 Surface Normal"
            normal_map.location = (640, -160)
            normal_map.inputs["Strength"].default_value = 1.0
            links.new(packed_normal.outputs["Color"], normal_map.inputs["Color"])
            surface_normal = normal_map.outputs["Normal"]

    mask_path = first_variant_path(variants, "mask")
    if mask_path is not None:
        image = load_image(mask_path)
        if image is not None:
            image.colorspace_settings.name = "Non-Color"
            mask = nodes.new("ShaderNodeTexImage")
            mask.name = "G4 Recolor Mask"
            mask.image = image
            mask.location = (-980, 580)
            channels = nodes.new("ShaderNodeSeparateColor")
            channels.location = (-760, 580)
            links.new(mask.outputs["Color"], channels.inputs["Color"])
            for index, channel in enumerate(("Red", "Green", "Blue")):
                tint = nodes.new("ShaderNodeMixRGB")
                tint.name = f"G4 Mask {channel} Tint"
                tint.label = f"G4 Mask {channel} Tint"
                tint.blend_type = "MULTIPLY"
                tint.location = (-520 + index * 180, 430)
                tint.inputs[2].default_value = (1.0, 1.0, 1.0, 1.0)
                links.new(channels.outputs[channel], tint.inputs[0])
                links.new(base_color, tint.inputs[1])
                base_color = tint.outputs["Color"]

    occlusion_channels = None
    occlusion_path = first_variant_path(variants, "occlusion")
    if occlusion_path is not None:
        image = load_image(occlusion_path)
        if image is not None:
            image.colorspace_settings.name = "Non-Color"
            occlusion = nodes.new("ShaderNodeTexImage")
            occlusion.name = "G4 Occlusion"
            occlusion.image = image
            occlusion.location = (-980, 760)
            occlusion_channels = nodes.new("ShaderNodeSeparateColor")
            occlusion_channels.name = "G4 Occlusion Channels"
            occlusion_channels.location = (-760, 760)
            links.new(occlusion.outputs["Color"], occlusion_channels.inputs["Color"])

    color_output, toon_factor, shadow_mix, native_highlight, native_underlight = build_character_lighting(
        nodes, links, base_color, occlusion_channels, surface_normal
    )

    line_path = first_variant_path(variants, "line")
    line_informative = False
    if line_path is not None:
        image = load_image(line_path)
        # Character packages commonly bind an 8x8 solid-blue ``*line`` DDS
        # as a shader default.  It carries no painted line information and is
        # not one of the character's authored surface maps, so do not turn it
        # into an artificial inner rim in Blender.
        if image is not None and max(image.size) > 8:
            image.colorspace_settings.name = "Non-Color"
            line_texture = nodes.new("ShaderNodeTexImage")
            line_texture.name = "G4 Line Parameter"
            line_texture.label = line_path.name
            line_texture.image = image
            line_texture.location = (-180, -520)
            line_informative = True
            line_channels = nodes.new("ShaderNodeSeparateColor")
            line_channels.name = "G4 Line Channels"
            line_channels.location = (20, -520)
            line_facing = nodes.new("ShaderNodeLayerWeight")
            line_facing.name = "G4 Line Facing"
            line_facing.location = (20, -620)
            line_edge = nodes.new("ShaderNodeMath")
            line_edge.name = "G4 UV Outline Width"
            line_edge.operation = "POWER"
            line_edge.inputs[1].default_value = 4.0 if line_informative else 10.0
            line_edge.location = (210, -620)
            line_weight = nodes.new("ShaderNodeMath")
            line_weight.name = "G4 UV Outline Mask"
            line_weight.operation = "MULTIPLY"
            line_weight.location = (390, -560)
            contour_edge = nodes.new("ShaderNodeMath")
            contour_edge.name = "G4 Under Rim Width"
            contour_edge.operation = "POWER"
            contour_edge.inputs[1].default_value = 2.5
            contour_edge.location = (210, -700)
            contour_mask = nodes.new("ShaderNodeMath")
            contour_mask.name = "G4 Under Rim Mask"
            contour_mask.operation = "MULTIPLY"
            contour_mask.location = (390, -680)
            contour_strength = nodes.new("ShaderNodeMath")
            contour_strength.name = "G4 Under Rim Strength"
            contour_strength.operation = "MULTIPLY"
            contour_strength.inputs[1].default_value = 0.48 if line_informative else 0.12
            contour_strength.location = (570, -680)
            contour_shadow = nodes.new("ShaderNodeMixRGB")
            contour_shadow.name = "G4 Warm Under Rim"
            contour_shadow.blend_type = "MULTIPLY"
            contour_shadow.inputs[2].default_value = (0.68, 0.52, 0.48, 1.0)
            contour_shadow.location = (570, 440)
            line_composite = nodes.new("ShaderNodeMixRGB")
            line_composite.name = "G4 UV Outline Composite"
            line_composite.inputs[2].default_value = (0.018, 0.012, 0.018, 1.0)
            line_composite.location = (570, 360)
            links.new(line_texture.outputs["Color"], line_channels.inputs["Color"])
            links.new(line_facing.outputs["Fresnel"], line_edge.inputs[0])
            links.new(line_facing.outputs["Fresnel"], contour_edge.inputs[0])
            links.new(line_edge.outputs[0], line_weight.inputs[0])
            links.new(line_channels.outputs["Blue"], line_weight.inputs[1])
            links.new(contour_edge.outputs[0], contour_mask.inputs[0])
            links.new(line_channels.outputs["Blue"], contour_mask.inputs[1])
            links.new(contour_mask.outputs[0], contour_strength.inputs[0])
            links.new(contour_strength.outputs[0], contour_shadow.inputs[0])
            links.new(color_output, contour_shadow.inputs[1])
            links.new(line_weight.outputs[0], line_composite.inputs[0])
            links.new(contour_shadow.outputs["Color"], line_composite.inputs[1])
            color_output = line_composite.outputs["Color"]

    specular_mask_path = first_variant_path(variants, "specular_mask")
    specular_path = first_variant_path(variants, "specular")
    if specular_mask_path is not None and specular_path is not None:
        image = load_image(specular_mask_path)
        specular_image = load_image(specular_path)
        if image is not None and specular_image is not None:
            image.colorspace_settings.name = "Non-Color"
            specular_image.colorspace_settings.name = "Non-Color"
            specular_mask = nodes.new("ShaderNodeTexImage")
            specular_mask.name = "G4 Specular Mask"
            specular_mask.image = image
            specular_mask.location = (-420, -760)
            normal_source = surface_normal
            if normal_source is None:
                coordinates = nodes.new("ShaderNodeNewGeometry")
                coordinates.location = (-660, -980)
                normal_source = coordinates.outputs["Normal"]
            view_normal = nodes.new("ShaderNodeVectorTransform")
            view_normal.name = "G4 View Normal"
            view_normal.vector_type = "NORMAL"
            view_normal.convert_from = "WORLD"
            view_normal.convert_to = "CAMERA"
            view_normal.location = (-460, -980)
            sphere_mapping = nodes.new("ShaderNodeMapping")
            sphere_mapping.name = "G4 Sphere Projection"
            sphere_mapping.inputs["Location"].default_value = (0.5, 0.5, 0.0)
            sphere_mapping.inputs["Scale"].default_value = (0.5, 0.5, 1.0)
            sphere_mapping.location = (-260, -980)
            specular_shape = nodes.new("ShaderNodeTexImage")
            specular_shape.name = "G4 Specular Shape"
            specular_shape.image = specular_image
            specular_shape.extension = "CLIP"
            specular_shape.location = (-40, -980)
            shape_multiply = nodes.new("ShaderNodeMixRGB")
            shape_multiply.name = "G4 Matcap Mask"
            shape_multiply.blend_type = "MULTIPLY"
            shape_multiply.inputs[0].default_value = 1.0
            shape_multiply.location = (180, -820)
            lit_specular = nodes.new("ShaderNodeMixRGB")
            lit_specular.name = "G4 Lit Matcap"
            lit_specular.blend_type = "MULTIPLY"
            lit_specular.inputs[0].default_value = 1.0
            lit_specular.location = (380, -720)
            links.new(normal_source, view_normal.inputs["Vector"])
            links.new(view_normal.outputs["Vector"], sphere_mapping.inputs["Vector"])
            links.new(sphere_mapping.outputs["Vector"], specular_shape.inputs["Vector"])
            links.new(specular_shape.outputs["Color"], shape_multiply.inputs[1])
            links.new(specular_mask.outputs["Color"], shape_multiply.inputs[2])
            links.new(shape_multiply.outputs["Color"], lit_specular.inputs[1])
            links.new(shadow_mix.outputs[2], lit_specular.inputs[2])
            spec_multiply = nodes.new("ShaderNodeMixRGB")
            spec_multiply.name = "G4 Specular Strength"
            spec_multiply.blend_type = "MULTIPLY"
            spec_multiply.inputs[0].default_value = 0.22
            spec_multiply.inputs[2].default_value = (0.42, 0.42, 0.42, 1.0)
            spec_multiply.location = (560, -680)
            spec_add = nodes.new("ShaderNodeVectorMath")
            spec_add.name = "G4 Specular Composite"
            spec_add.operation = "ADD"
            spec_add.location = (760, 80)
            links.new(lit_specular.outputs["Color"], spec_multiply.inputs[1])
            links.new(color_output, spec_add.inputs[0])
            links.new(spec_multiply.outputs["Color"], spec_add.inputs[1])
            color_output = spec_add.outputs[0]

    highlight_add = nodes.new("ShaderNodeMixRGB")
    highlight_add.name = "G4 Highlight"
    highlight_add.blend_type = "ADD"
    # Native charaHighColor is normally around 0.3 in the captured profiles;
    # the previous .06 was effectively invisible except at grazing angles.
    highlight_add.inputs[2].default_value = (0.30, 0.30, 0.30, 1.0)
    highlight_add.location = (800, 250)
    underlight_add = nodes.new("ShaderNodeMixRGB")
    underlight_add.name = "G4 Under Light"
    underlight_add.blend_type = "ADD"
    # Common profiles use charaUnderRimColor=(.02,.075,.10) with rate 1.45.
    # Keep the default restrained because the factor already contains both
    # grazing angle and the unlit-side mask.
    underlight_add.inputs[2].default_value = (0.02, 0.075, 0.10, 1.0)
    underlight_add.location = (980, 250)
    links.new(native_highlight, highlight_add.inputs[0])
    links.new(color_output, highlight_add.inputs[1])
    links.new(native_underlight, underlight_add.inputs[0])
    links.new(highlight_add.outputs["Color"], underlight_add.inputs[1])
    color_output = underlight_add.outputs["Color"]

    wetness = nodes.new("ShaderNodeValue")
    wetness.name = "G4 Wetness"
    wetness.label = "G4 Wetness"
    wetness.outputs[0].default_value = 0.0
    wetness.location = (620, -610)
    wet_diffuse = nodes.new("ShaderNodeMixRGB")
    wet_diffuse.name = "G4 Wet Diffuse"
    wet_diffuse.blend_type = "MULTIPLY"
    wet_diffuse.inputs[2].default_value = (0.82, 0.85, 0.88, 1.0)
    wet_diffuse.location = (1160, 250)
    wet_facing = nodes.new("ShaderNodeLayerWeight")
    wet_facing.name = "G4 Wet Facing"
    wet_facing.inputs["Blend"].default_value = 0.18
    wet_facing.location = (980, -610)
    if surface_normal is not None:
        links.new(surface_normal, wet_facing.inputs["Normal"])
    wet_glossy_ramp = nodes.new("ShaderNodeValToRGB")
    wet_glossy_ramp.name = "G4 Wet Specular"
    wet_glossy_ramp.color_ramp.interpolation = "CONSTANT"
    wet_glossy_ramp.color_ramp.elements[0].color = (0.0, 0.0, 0.0, 1.0)
    wet_glossy_ramp.color_ramp.elements[1].position = 0.72
    wet_glossy_ramp.color_ramp.elements[1].color = (0.22, 0.26, 0.30, 1.0)
    wet_glossy_ramp.location = (1340, -610)
    wet_add = nodes.new("ShaderNodeMixRGB")
    wet_add.name = "G4 Wet Composite"
    wet_add.blend_type = "ADD"
    wet_add.location = (1520, 250)
    links.new(wetness.outputs[0], wet_diffuse.inputs[0])
    links.new(color_output, wet_diffuse.inputs[1])
    links.new(wet_facing.outputs["Facing"], wet_glossy_ramp.inputs["Fac"])
    links.new(wetness.outputs[0], wet_add.inputs[0])
    links.new(wet_diffuse.outputs["Color"], wet_add.inputs[1])
    links.new(wet_glossy_ramp.outputs["Color"], wet_add.inputs[2])
    color_output = wet_add.outputs["Color"]

    emission = nodes.new("ShaderNodeEmission")
    emission.location = (820, 180)
    emission.inputs["Strength"].default_value = 1.0
    links.new(color_transfer(nodes, links, color_output, encode=False, approximate=True), emission.inputs["Color"])
    add_outline_outputs(nodes, links)
    alpha_output = base.outputs.get("Alpha")
    alpha_path = first_variant_path(variants, "alpha_red")
    if alpha_path is not None:
        image = load_image(alpha_path)
        if image is not None:
            image.colorspace_settings.name = "Non-Color"
            alpha_texture = nodes.new("ShaderNodeTexImage")
            alpha_texture.name = "G4 Alpha Mask"
            alpha_texture.label = alpha_path.name
            alpha_texture.image = image
            alpha_texture.location = (420, 600)
            alpha_separate = nodes.new("ShaderNodeSeparateColor")
            alpha_separate.location = (610, 600)
            links.new(alpha_texture.outputs["Color"], alpha_separate.inputs["Color"])
            alpha_output = alpha_separate.outputs["Red"]
    if alpha_output is not None and (alpha_path is not None or material.get("g4_native_alpha_blend", False) or name_implies_alpha(material.name, base_path)):
        transparent = nodes.new("ShaderNodeBsdfTransparent")
        transparent.location = (820, 20)
        mix_shader = nodes.new("ShaderNodeMixShader")
        mix_shader.location = (1020, 100)
        links.new(alpha_output, mix_shader.inputs[0])
        links.new(transparent.outputs["BSDF"], mix_shader.inputs[1])
        links.new(emission.outputs["Emission"], mix_shader.inputs[2])
        links.new(mix_shader.outputs["Shader"], output.inputs["Surface"])
        set_transparent_material(material)
    else:
        links.new(emission.outputs["Emission"], output.inputs["Surface"])
    material["g4_level5_toon"] = True
    material["g4_base_texture"] = str(base_path)
    material["g4_recolor_mask"] = str(mask_path) if mask_path is not None else ""
    material["g4_normal_texture"] = str(normal_path) if normal_path is not None else ""
    material["g4_normal_encoding"] = (
        character_normal_encoding(normal_path) if normal_path is not None else ""
    )
    material["g4_line_texture"] = str(line_path) if line_path is not None else ""
    material["g4_line_informative"] = line_informative
    material["g4_toon_scene_gradient"] = "in_texGrd: chrGrd_01 UNORM alpha rows 254/250; capture 16"
    annotate_current_toon_material(material, variants)
    if debug is not None:
        debug.append(
            f"[toon] {material.name}: oc={occlusion_path and occlusion_path.name} "
            f"line={line_path and line_path.name} sp={specular_path and specular_path.name} "
            f"spm={specular_mask_path and specular_mask_path.name} "
            f"nrm={normal_path and normal_path.name} "
            f"line_map={line_informative}"
        )
    return True


def apply_material_texture_variants(
    summary: dict,
    debug: list[str] | None = None,
    imported_names: set[str] | None = None,
) -> None:
    textures = [Path(path) for path in summary.get("textures", [])]
    if not textures:
        if debug is not None:
            debug.append("[summary-pass] no textures in exporter summary")
        return

    by_key = build_texture_index(textures)
    if debug is not None:
        debug.append(f"[summary-pass] textures={len(textures)} keys={len(by_key)} materials={len(summary.get('materials', {}))}")

    imported_materials = None
    if imported_names is not None:
        imported_materials = {
            slot.material
            for object_name in imported_names
            if (obj := bpy.data.objects.get(object_name)) is not None
            for slot in obj.material_slots
            if slot.material is not None
        }

    for material_name, diffuse_path_text in summary.get("materials", {}).items():
        if not diffuse_path_text:
            if debug is not None:
                debug.append(f"[summary-pass] {material_name}: no diffuse path in summary")
            continue
        diffuse_path = Path(diffuse_path_text)
        material = find_material(material_name, diffuse_path, imported_materials)
        fallback_variants = {}
        for key in material_variant_keys(material_name, diffuse_path):
            fallback_variants.update(by_key.get(key, {}))
        variants = variants_from_report(summary, material_name, diffuse_path, fallback_variants)
        if material is None:
            if debug is not None:
                debug.append(
                    f"[summary-pass] {material_name}: material not found; diffuse={diffuse_path.name} "
                    f"keys={material_variant_keys(material_name, diffuse_path)} variants={list(variants)}"
                )
            continue
        if debug is not None:
            debug.append(
                f"[summary-pass] {material.name}: diffuse={diffuse_path.name} "
                f"keys={material_variant_keys(material_name, diffuse_path)} variants={list(variants)}"
            )

        material.use_nodes = True
        tree = material.node_tree
        if tree is None:
            continue
        nodes = tree.nodes
        links = tree.links
        principled = principled_node(nodes)
        if principled is None:
            continue

        base_image = load_image(diffuse_path)
        base_input = node_input(principled, "Base Color")
        if base_image is not None and base_input is not None:
            tex = image_texture_node(nodes, base_image)
            link_to_input(links, tex.outputs["Color"], base_input)
            if debug is not None:
                debug.append(f"[summary-pass] {material.name}: linked base {diffuse_path.name}")
        elif debug is not None:
            debug.append(f"[summary-pass] {material.name}: skipped base image={base_image is not None} input={base_input is not None}")

        alpha_path = first_variant_path(variants, "alpha_red")
        if alpha_path is None and name_implies_alpha(material_name, diffuse_path):
            alpha_path = first_variant_path(variants, "mask")
        if alpha_path is not None:
            image = load_image(alpha_path)
            alpha_input = node_input(principled, "Alpha")
            if image is not None and alpha_input is not None:
                image.colorspace_settings.name = "Non-Color"
                tex = image_texture_node(nodes, image)
                sep = nodes.new(type="ShaderNodeSeparateColor")
                links.new(tex.outputs["Color"], sep.inputs["Color"])
                link_to_input(links, sep.outputs["Red"], alpha_input)
                set_transparent_material(material)
                if debug is not None:
                    debug.append(f"[summary-pass] {material.name}: linked alpha mask {alpha_path.name}")
            elif debug is not None:
                debug.append(
                    f"[summary-pass] {material.name}: failed alpha mask {alpha_path.name} "
                    f"image={image is not None} input={alpha_input is not None}"
                )
        elif texture_role(diffuse_path) == "transparent_base":
            image = load_image(diffuse_path)
            alpha_input = node_input(principled, "Alpha")
            if image is not None and alpha_input is not None:
                tex = image_texture_node(nodes, image)
                link_to_input(links, tex.outputs["Alpha"], alpha_input)
                set_transparent_material(material)
                if debug is not None:
                    debug.append(f"[summary-pass] {material.name}: linked base alpha {diffuse_path.name}")
        elif name_implies_alpha(material_name, diffuse_path):
            if not connect_base_texture_alpha(material, principled):
                image = load_image(diffuse_path)
                alpha_input = node_input(principled, "Alpha")
                if image is not None and alpha_input is not None:
                    tex = image_texture_node(nodes, image)
                    link_to_input(links, tex.outputs["Alpha"], alpha_input)
                    set_transparent_material(material)
                    if debug is not None:
                        debug.append(f"[summary-pass] {material.name}: linked implied base alpha {diffuse_path.name}")

        normal_path = first_variant_path(variants, "normal", "normal_or_packed")
        if normal_path is not None:
            image = load_image(normal_path)
            normal_input = node_input(principled, "Normal")
            if image is not None and normal_input is not None:
                image.colorspace_settings.name = "Non-Color"
                tex = image_texture_node(nodes, image)
                normal = nodes.new(type="ShaderNodeNormalMap")
                links.new(tex.outputs["Color"], normal.inputs["Color"])
                link_to_input(links, normal.outputs["Normal"], normal_input)
                if debug is not None:
                    debug.append(f"[summary-pass] {material.name}: linked normal {normal_path.name}")
            elif debug is not None:
                debug.append(
                    f"[summary-pass] {material.name}: failed normal {normal_path.name} "
                    f"image={image is not None} input={normal_input is not None}"
                )

        configure_victory_road_map_surface(material, principled, diffuse_path, variants, debug)


def apply_auxiliary_textures_to_imported_materials(
    imported_names: set[str],
    summary: dict,
    debug: list[str] | None = None,
    apply_styling: bool = True,
) -> None:
    materials = []
    seen = set()
    for object_name in imported_names:
        obj = bpy.data.objects.get(object_name)
        if obj is None:
            continue
        for slot in obj.material_slots:
            material = slot.material
            if material is not None and material.name not in seen:
                seen.add(material.name)
                materials.append(material)

    available = all_available_texture_paths(summary)
    by_key = build_texture_index(available)
    if debug is not None:
        debug.append(
            f"[post-pass] imported_objects={len(imported_names)} materials={len(materials)} "
            f"available_textures={len(available)} keys={len(by_key)}"
        )
        for key in sorted(by_key)[:200]:
            roles = ", ".join(f"{role}:{path.name}" for role, path in sorted(by_key[key].items()))
            debug.append(f"[texture-key] {key} -> {roles}")
    for material in materials:
        if material.get("g4_map_source"):
            continue
        material.use_nodes = True
        tree = material.node_tree
        if tree is None:
            if debug is not None:
                debug.append(f"[post-pass] {material.name}: no node tree")
            continue
        principled = principled_node(tree.nodes)
        if principled is None:
            if debug is not None:
                debug.append(f"[post-pass] {material.name}: no principled node; nodes={[node.type for node in tree.nodes]}")
            continue
        base_path = material_base_image_path(material)
        if base_path is None:
            if debug is not None:
                image_nodes = [
                    node.image.name if node.type == "TEX_IMAGE" and node.image is not None else node.type
                    for node in tree.nodes
                ]
                debug.append(f"[post-pass] {material.name}: no base image path; nodes={image_nodes}")
            continue
        native_record = next((record for record in summary.get("material_records", [])
                              if blender_base_name(record.get("name") or "") == blender_base_name(material.name)), None)
        if native_record is not None:
            states = dict(native_record.get("render_states", []))
            material["g4_native_alpha_blend"] = states.get(6) == 1 and states.get(9) == 4 and states.get(10) == 5
            if material["g4_native_alpha_blend"]:
                connect_base_texture_alpha(material, principled)
                set_transparent_material(material)
        variants = material_variants_from_index(material.name, base_path, by_key)
        keys = material_variant_keys(material.name, base_path)
        if debug is not None:
            debug.append(
                f"[post-pass] {material.name}: base={base_path.name} keys={keys} "
                f"variants={{{', '.join(f'{role}:{path.name}' for role, path in sorted(variants.items()))}}} "
                f"implies_alpha={name_implies_alpha(material.name, base_path)}"
            )
        alpha_path = first_variant_path(variants, "alpha_red")
        if alpha_path is None and name_implies_alpha(material.name, base_path):
            alpha_path = first_variant_path(variants, "mask")
        if alpha_path is not None:
            connect_alpha_mask(material, principled, alpha_path, debug)
        elif name_implies_alpha(material.name, base_path):
            linked = connect_base_texture_alpha(material, principled)
            if debug is not None:
                debug.append(f"[post-pass] {material.name}: fallback base alpha linked={linked}")
        elif debug is not None:
            debug.append(f"[post-pass] {material.name}: no alpha candidate")

        normal_path = first_variant_path(variants, "normal", "normal_or_packed")
        if normal_path is not None:
            connect_normal_map(material, principled, normal_path, debug)
        elif debug is not None:
            debug.append(f"[post-pass] {material.name}: no normal candidate")
        configure_victory_road_map_surface(material, principled, base_path, variants, debug)
        if apply_styling:
            apply_level5_toon_shader(material, base_path, variants, debug)


CHARACTER_PARAMETER_SOCKETS = (
    ("Saturation", "g4_saturation", 1.0, 0.0, 2.0),
    ("Brightness", "g4_brightness", 1.0, 0.0, 2.0),
    ("Light Floor", "g4_light_floor", 0.5, 0.0, 1.0),
    ("Shadow Floor", "g4_shadow_floor", 0.5, 0.0, 1.0),
    ("Normal Strength", "g4_normal_strength", 1.0, 0.0, 2.0),
    ("Specular Strength", "g4_specular_strength", 0.22, 0.0, 2.0),
    ("Wetness", "g4_wetness", 0.0, 0.0, 1.0),
)

CHARACTER_MASK_COLOR_SOCKETS = (
    ("Mask Red Color", "g4_mask_red_color", (1.0, 1.0, 1.0, 1.0)),
    ("Mask Green Color", "g4_mask_green_color", (1.0, 1.0, 1.0, 1.0)),
    ("Mask Blue Color", "g4_mask_blue_color", (1.0, 1.0, 1.0, 1.0)),
)

CHARACTER_TEXTURE_NODE_SLOTS = (
    ("Base", "G4 Base", "base"),
    ("Recolor Mask", "G4 Recolor Mask", "mask"),
    ("Normal", "G4 Normal", "normal"),
    ("Occlusion", "G4 Occlusion", "occlusion"),
    ("Line Parameter", "G4 Line Parameter", "line"),
    ("Specular Mask", "G4 Specular Mask", "specular_mask"),
    ("Specular Shape", "G4 Specular Shape", "specular"),
    ("Alpha Mask", "G4 Alpha Mask", "alpha_red"),
)


def character_parameter_node_group():
    name = "Level-5 Character Parameters"
    group = bpy.data.node_groups.get(name)
    if group is not None and group.get("g4_parameter_schema") == 4:
        return group
    preserve_interface = group is not None and group.get("g4_parameter_schema") == 3
    if group is None:
        group = bpy.data.node_groups.new(name, "GeometryNodeTree")
    group.nodes.clear()
    if preserve_interface:
        inputs = {item.name: item for item in group.interface.items_tree
                  if item.item_type == "SOCKET" and item.in_out == "INPUT"}
        geometry_in = inputs["Geometry"]
        geometry_out = next(item for item in group.interface.items_tree
                            if item.item_type == "SOCKET" and item.in_out == "OUTPUT")
        sockets = [inputs[item[0]] for item in (*CHARACTER_PARAMETER_SOCKETS, *CHARACTER_MASK_COLOR_SOCKETS)]
    else:
        for item in tuple(group.interface.items_tree):
            group.interface.remove(item)
        geometry_in = group.interface.new_socket(name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
        geometry_out = group.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
        sockets = []
        for label, _, default, minimum, maximum in CHARACTER_PARAMETER_SOCKETS:
            socket = group.interface.new_socket(name=label, in_out="INPUT", socket_type="NodeSocketFloat")
            socket.default_value = default
            socket.min_value = minimum
            socket.max_value = maximum
            sockets.append(socket)
        mask_panel = group.interface.new_panel(name="Mask Recolor")
        for label, _, default in CHARACTER_MASK_COLOR_SOCKETS:
            socket = group.interface.new_socket(
                name=label,
                in_out="INPUT",
                socket_type="NodeSocketColor",
                parent=mask_panel,
            )
            socket.default_value = default
            sockets.append(socket)

    input_node = group.nodes.new("NodeGroupInput")
    output_node = group.nodes.new("NodeGroupOutput")
    geometry = input_node.outputs[geometry_in.identifier]
    values = []
    # Packing reduces per-mesh attribute buffers without changing modifier sockets.
    for start in range(0, len(CHARACTER_PARAMETER_SOCKETS), 4):
        combine = group.nodes.new("FunctionNodeCombineColor")
        combine.mode = "RGB"
        for component, socket in enumerate(sockets[start:min(start + 4, len(CHARACTER_PARAMETER_SOCKETS))]):
            group.links.new(input_node.outputs[socket.identifier], combine.inputs[component])
        values.append((f"g4_character_controls_{start // 4}", combine.outputs[0]))
    values.extend((attribute_name, input_node.outputs[socket.identifier])
                  for (_, attribute_name, _), socket in
                  zip(CHARACTER_MASK_COLOR_SOCKETS, sockets[len(CHARACTER_PARAMETER_SOCKETS):]))
    for index, (attribute_name, value) in enumerate(values):
        store = group.nodes.new("GeometryNodeStoreNamedAttribute")
        store.data_type = "FLOAT_COLOR"
        store.domain = "POINT"
        store.location = (-300 + index * 180, -index * 90)
        store.inputs["Name"].default_value = attribute_name
        group.links.new(geometry, store.inputs["Geometry"])
        group.links.new(value, store.inputs["Value"])
        geometry = store.outputs["Geometry"]
    group.links.new(geometry, output_node.inputs[geometry_out.identifier])
    group["g4_parameter_schema"] = 4
    return group


def modifier_input_value(modifier, socket_identifier: str, default):
    inputs = getattr(getattr(modifier, "properties", None), "inputs", None)
    socket = getattr(inputs, socket_identifier, None) if inputs is not None else None
    if socket is not None and hasattr(socket, "value"):
        return socket.value
    try:
        return modifier.get(socket_identifier, default)
    except TypeError:
        return default


def set_modifier_input_value(modifier, socket_identifier: str, value) -> bool:
    inputs = getattr(getattr(modifier, "properties", None), "inputs", None)
    socket = getattr(inputs, socket_identifier, None) if inputs is not None else None
    if socket is not None and hasattr(socket, "value"):
        socket.value = value
        return True
    try:
        modifier[socket_identifier] = value
        return True
    except TypeError:
        return False


def apply_character_skin_mask_color(objects, color: tuple[float, float, float, float] | None) -> int:
    """Apply CHARA_MODEL_INFO[16] to the red skin-mask channel."""
    if color is None:
        return 0
    applied = 0
    for obj in objects:
        if obj is None or obj.type != "MESH":
            continue
        modifier = level5_character_parameter_modifier(obj)
        group = modifier.node_group if modifier is not None else None
        if group is None:
            continue
        socket = next(
            (
                item
                for item in group.interface.items_tree
                if getattr(item, "in_out", None) == "INPUT" and item.name == "Mask Red Color"
            ),
            None,
        )
        if socket is None or not set_modifier_input_value(modifier, socket.identifier, color):
            continue
        obj["g4_skin_color_rgba"] = "".join(f"{round(channel * 255):02X}" for channel in color)
        applied += 1
    return applied


def character_shader_attribute(material, label: str, attribute_name: str, color: bool = False):
    if not color:
        index = next(i for i, item in enumerate(CHARACTER_PARAMETER_SOCKETS) if item[1] == attribute_name)
        nodes = material.node_tree.nodes
        name = f"G4 Packed Controls {index // 4}"
        attribute = nodes.get(name) or nodes.new("ShaderNodeAttribute")
        attribute.name = name
        attribute.attribute_name = f"g4_character_controls_{index // 4}"
        if index % 4 == 3:
            return attribute.outputs["Alpha"]
        components = nodes.get(name + " Components") or nodes.new("ShaderNodeSeparateColor")
        components.name = name + " Components"
        components.mode = "RGB"
        material.node_tree.links.new(attribute.outputs["Color"], components.inputs[0])
        return components.outputs[index % 4]
    nodes = material.node_tree.nodes
    node_name = f"G4 Control {label}"
    node = nodes.get(node_name) or nodes.new("ShaderNodeAttribute")
    node.name = node_name
    node.label = label
    node.attribute_name = attribute_name
    return node.outputs["Color"] if color else node.outputs["Fac"]


def connect_character_parameter_material(material) -> None:
    if material.node_tree is None or not material.get("g4_level5_toon"):
        return
    nodes = material.node_tree.nodes
    links = material.node_tree.links
    targets = {
        "Saturation": ("G4 Saturation", "Saturation"),
        "Brightness": ("G4 Saturation", "Value"),
        "Light Floor": ("G4 Toon Ambient", 1),
        "Shadow Floor": ("G4 Toon Ambient", 2),
        "Normal Strength": ("G4 Surface Normal", "Strength"),
        "Specular Strength": ("G4 Specular Strength", 0),
    }
    for label, attribute_name, _, _, _ in CHARACTER_PARAMETER_SOCKETS:
        source = character_shader_attribute(material, label, attribute_name)
        if label == "Wetness":
            for name in ("G4 Wet Diffuse", "G4 Wet Composite"):
                target = nodes.get(name)
                if target is not None:
                    links.new(source, target.inputs[0])
            continue
        target_spec = targets.get(label)
        if target_spec is None:
            continue
        node = nodes.get(target_spec[0])
        if node is None:
            continue
        socket = node.inputs.get(target_spec[1]) if isinstance(target_spec[1], str) else node.inputs[target_spec[1]]
        links.new(source, socket)
    for label, attribute_name, _ in CHARACTER_MASK_COLOR_SOCKETS:
        channel = label.split()[1]
        tint = nodes.get(f"G4 Mask {channel} Tint")
        if tint is not None:
            links.new(character_shader_attribute(material, label, attribute_name, color=True), tint.inputs[2])

    for node in tuple(nodes):
        if node.name.startswith("G4 Control ") and node.type == "ATTRIBUTE" and not any(output.is_linked for output in node.outputs):
            nodes.remove(node)


def material_uses_character_shader(material) -> bool:
    return material is not None and bool(material.get("g4_level5_toon"))


def object_needs_character_parameter_modifier(obj, force_character: bool = False) -> bool:
    if obj is None or obj.type != "MESH":
        return False
    if force_character:
        return True
    if obj.get("g4_character_model_source") or obj.get("g4_character_part_source"):
        return True
    source = str(obj.get("g4_native_model_source", "")).lower().replace("\\", "/")
    if "/chr/" in source or source.startswith("chr/"):
        return True
    return any(material_uses_character_shader(slot.material) for slot in obj.material_slots)


def configure_character_parameter_modifiers(imported_names: set[str], force_character: bool = False) -> int:
    group = character_parameter_node_group()
    created = 0
    input_sockets = {
        item.name: item
        for item in group.interface.items_tree
        if getattr(item, "in_out", None) == "INPUT" and item.name != "Geometry"
    }
    for object_name in imported_names:
        obj = bpy.data.objects.get(object_name)
        if not object_needs_character_parameter_modifier(obj, force_character=force_character):
            continue
        modifier = obj.modifiers.get("Level-5 Character Parameters")
        if modifier is None:
            modifier = obj.modifiers.new("Level-5 Character Parameters", "NODES")
            created += 1
        modifier.node_group = group
        for label, _, default, _, _ in CHARACTER_PARAMETER_SOCKETS:
            socket = input_sockets.get(label)
            if socket is not None:
                set_modifier_input_value(modifier, socket.identifier, default)
        for label, _, default in CHARACTER_MASK_COLOR_SOCKETS:
            socket = input_sockets.get(label)
            if socket is not None:
                set_modifier_input_value(modifier, socket.identifier, default)
        if obj.get("g4_mask_recolor_schema") != 1:
            for label, _, default in CHARACTER_MASK_COLOR_SOCKETS:
                socket = input_sockets.get(label)
                if socket is not None:
                    set_modifier_input_value(modifier, socket.identifier, default)
            obj["g4_mask_recolor_schema"] = 1
        for slot in obj.material_slots:
            if slot.material is not None:
                connect_character_parameter_material(slot.material)
    return created


def configure_environment_cubemap(summary: dict, debug: list[str] | None = None) -> bool:
    candidates = [Path(path) for path in summary.get("textures", []) if texture_role(Path(path)) == "environment"]
    if not candidates:
        return False
    path = next((item for item in candidates if "global" in item.stem.lower()), candidates[0])
    image = load_image(path)
    if image is None:
        if debug is not None:
            debug.append(f"[cubemap] failed to load converted environment {path.name}")
        return False

    world = bpy.context.scene.world
    if world is None:
        world = bpy.data.worlds.new("Level-5 G4 Environment")
        bpy.context.scene.world = world
    world.use_nodes = True
    tree = world.node_tree
    if tree is None:
        return False
    nodes = tree.nodes
    links = tree.links
    nodes.clear()
    output = nodes.new("ShaderNodeOutputWorld")
    output.location = (520, 0)
    background = nodes.new("ShaderNodeBackground")
    background.location = (260, 0)
    background.inputs["Strength"].default_value = 0.35
    environment = nodes.new("ShaderNodeTexEnvironment")
    environment.name = "G4 Environment Cubemap"
    environment.label = path.name
    environment.image = image
    environment.projection = "EQUIRECTANGULAR"
    links.new(environment.outputs["Color"], background.inputs["Color"])
    links.new(background.outputs["Background"], output.inputs["Surface"])
    world["g4_environment_cubemap"] = str(path)
    if debug is not None:
        debug.append(f"[cubemap] world environment={path.name} strength=0.35")
    return True


def configure_character_color_management(debug: list[str] | None = None) -> None:
    view = bpy.context.scene.view_settings
    view.view_transform = "Standard"
    view.look = "None"
    view.exposure = 0.0
    view.gamma = 1.0
    if debug is not None:
        debug.append("[color] character display transform=Standard exposure=0 gamma=1")


def mark_level5_internal_edges(obj) -> int:
    """Mark authored split seams without enabling Freestyle on every triangle."""
    mesh = obj.data
    finger_group = re.compile(
        r"(?:^|_)(?:[lr]_)?(?:thb|idx|mid|rng|pky|finger|fing|digit|nail)(?:_|$)",
        re.IGNORECASE,
    )
    facial_detail_group = re.compile(
        r"(?:head|hair|face|ear|neck|cheek|jaw|brow|nose|lip|mouth|eye|teeth|tongue|nail|finger|digit)",
        re.IGNORECASE,
    )
    detail_name = re.compile(
        r"(?:head|hair|face|ear|neck|cheek|jaw|brow|nose|lip|mouth|eye|teeth|tongue|eyelash|nail|finger|digit)",
        re.IGNORECASE,
    )
    open_detail_name = re.compile(
        r"(?:^|_)(?:mouth|teeth|tongue|lip|eye|pupil|eyelash|brow|nail|finger|fing|digit)(?:_|$)",
        re.IGNORECASE,
    )

    material_names = " ".join(
        slot.material.name for slot in obj.material_slots if slot.material is not None
    )
    object_material_name = f"{obj.name} {material_names}"
    detail_name_hint = bool(detail_name.search(object_material_name))
    open_detail_hint = bool(open_detail_name.search(object_material_name))

    def vertex_group_matches(vertex, pattern) -> bool:
        return any(
            item.group < len(obj.vertex_groups)
            and pattern.search(obj.vertex_groups[item.group].name)
            for item in vertex.groups
        )

    def belongs_to_finger(vertex) -> bool:
        return vertex_group_matches(vertex, finger_group)

    def belongs_to_facial_detail(vertex) -> bool:
        return vertex_group_matches(vertex, facial_detail_group)

    freestyle_attribute = None
    if hasattr(mesh, "attributes"):
        freestyle_attribute = mesh.attributes.get("freestyle_edge")
        if freestyle_attribute is None:
            freestyle_attribute = mesh.attributes.new(
                "freestyle_edge", type="BOOLEAN", domain="EDGE"
            )

    def set_freestyle_mark(edge, value: bool) -> None:
        if freestyle_attribute is not None:
            freestyle_attribute.data[edge.index].value = value
            return
        # Blender 4.5 and older expose the tag directly on MeshEdge. Blender
        # 5.0 moved it to the generic boolean attribute above.
        edge.use_freestyle_mark = value

    bounds = [obj.matrix_world @ vertex.co for vertex in mesh.vertices]
    if bounds:
        min_bound = Vector((min(co.x for co in bounds), min(co.y for co in bounds), min(co.z for co in bounds)))
        max_bound = Vector((max(co.x for co in bounds), max(co.y for co in bounds), max(co.z for co in bounds)))
        diagonal = (max_bound - min_bound).length
    else:
        diagonal = 1.0
    position_epsilon = max(diagonal * 1e-5, 1e-5)
    min_duplicate_length = max(diagonal * 0.006, 1e-4)

    def position_key(co: Vector) -> tuple[int, int, int]:
        world = obj.matrix_world @ co
        return (
            round(world.x / position_epsilon),
            round(world.y / position_epsilon),
            round(world.z / position_epsilon),
        )

    def duplicate_edge_key(edge) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
        first, second = (position_key(mesh.vertices[index].co) for index in edge.vertices)
        return tuple(sorted((first, second)))

    polygons_by_edge: dict[tuple[int, int], list] = {}
    for polygon in mesh.polygons:
        for edge_key in polygon.edge_keys:
            polygons_by_edge.setdefault(tuple(sorted(edge_key)), []).append(polygon)

    duplicated_boundaries: dict[tuple[tuple[int, int, int], tuple[int, int, int]], list[tuple]] = {}
    for edge in mesh.edges:
        polygons = polygons_by_edge.get(tuple(sorted(edge.key)), ())
        if len(polygons) == 1:
            duplicated_boundaries.setdefault(duplicate_edge_key(edge), []).append((edge, polygons[0]))

    authored_duplicate_edges: set[int] = set()
    for boundary_edges in duplicated_boundaries.values():
        if len(boundary_edges) < 2:
            continue
        material_indices = {polygon.material_index for _edge, polygon in boundary_edges}
        has_material_seam = len(material_indices) > 1
        has_normal_split = any(
            first_polygon.normal.angle(second_polygon.normal) >= math.radians(12.0)
            for index, (_first_edge, first_polygon) in enumerate(boundary_edges)
            for _second_edge, second_polygon in boundary_edges[index + 1:]
        )
        if not (has_material_seam or has_normal_split or detail_name_hint):
            continue
        for edge, _polygon in boundary_edges:
            start, end = (mesh.vertices[index].co for index in edge.vertices)
            direction = obj.matrix_world.to_3x3() @ (end - start)
            if direction.length < min_duplicate_length:
                continue
            has_facial_detail_weight = any(
                belongs_to_facial_detail(mesh.vertices[index]) for index in edge.vertices
            )
            strong_authored_split = has_material_seam and has_normal_split
            if detail_name_hint or has_facial_detail_weight or strong_authored_split:
                authored_duplicate_edges.add(edge.index)

    marked = 0
    for edge in mesh.edges:
        set_freestyle_mark(edge, False)
        polygons = polygons_by_edge.get(tuple(sorted(edge.key)), ())
        if edge.index in authored_duplicate_edges:
            set_freestyle_mark(edge, True)
            marked += 1
            continue
        if len(polygons) == 1 and (
            all(belongs_to_finger(mesh.vertices[index]) for index in edge.vertices)
            or open_detail_hint
        ):
            # Fingernails and facial inserts are authored as open surfaces in
            # several character bodies. Their perimeter is a source detail
            # line, not a hull, so preserve it as an explicit edge mark.
            set_freestyle_mark(edge, True)
            marked += 1
            continue
    return marked


EDGE2_PREVIEW_MODIFIER_NAME = "G4 edge2 Preview"
EDGE2_PREVIEW_GROUP_NAME = "G4 edge2 Preview Geometry"
EDGE2_PREVIEW_MATERIAL_NAME = "G4 edge2 Preview"
EDGE2_PREVIEW_COLOR = (0.018, 0.012, 0.018, 1.0)


def edge2_preview_material():
    material = bpy.data.materials.get(EDGE2_PREVIEW_MATERIAL_NAME)
    created = material is None
    if created:
        material = bpy.data.materials.new(EDGE2_PREVIEW_MATERIAL_NAME)
    material.use_nodes = True
    nodes = material.node_tree.nodes
    links = material.node_tree.links
    emission = nodes.get("G4 edge2 Color")
    if created or emission is None:
        nodes.clear()
        output = nodes.new("ShaderNodeOutputMaterial")
        transparent = nodes.new("ShaderNodeBsdfTransparent")
        emission = nodes.new("ShaderNodeEmission")
        emission.name = "G4 edge2 Color"
        mix = nodes.new("ShaderNodeMixShader")
        facing = nodes.new("ShaderNodeNewGeometry")
        # The native edge2 pixel shader writes a material edge colour.  The
        # front side of the expanded shell stays transparent; only the
        # grazing back-facing part becomes the visible outline.
        links.new(facing.outputs["Backfacing"], mix.inputs[0])
        links.new(transparent.outputs["BSDF"], mix.inputs[1])
        links.new(emission.outputs["Emission"], mix.inputs[2])
        links.new(mix.outputs["Shader"], output.inputs["Surface"])
    # Older scenes may contain the provisional event edgeColor animation.
    # It was the raw grey edge buffer, not the final dark character line, so
    # migrate it once when this addon-owned material is reused.
    if material.get("g4_edge2_color_mode") != "dark_render":
        if material.node_tree.animation_data is not None:
            material.node_tree.animation_data_clear()
        material["g4_edge2_color_mode"] = "dark_render"
    emission.inputs["Color"].default_value = EDGE2_PREVIEW_COLOR
    emission.inputs["Strength"].default_value = 1.0
    set_transparent_material(material)
    material["g4_edge2_color_source"] = "CBUSE_UB_MODEL_MATERIAL_IDX[29].xyz"
    return material


def edge2_preview_node_group():
    material = edge2_preview_material()
    group = bpy.data.node_groups.get(EDGE2_PREVIEW_GROUP_NAME)
    if group is not None and group.get("g4_edge2_preview_schema") == 5:
        return group
    if group is None:
        group = bpy.data.node_groups.new(EDGE2_PREVIEW_GROUP_NAME, "GeometryNodeTree")
    else:
        group.nodes.clear()
        for item in tuple(group.interface.items_tree):
            group.interface.remove(item)

    geometry_in = group.interface.new_socket(
        name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry"
    )
    geometry_out = group.interface.new_socket(
        name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry"
    )
    nodes = group.nodes
    links = group.links
    input_node = nodes.new("NodeGroupInput")
    output_node = nodes.new("NodeGroupOutput")
    set_position = nodes.new("GeometryNodeSetPosition")
    set_position.name = "G4 edge2 Model-Space Offset"
    camera_transform = nodes.new("GeometryNodeTransform")
    camera_transform.name = "G4 edge2 To Camera"
    restore_transform = nodes.new("GeometryNodeTransform")
    restore_transform.name = "G4 edge2 From Camera"
    self_object = nodes.new("GeometryNodeSelfObject")
    self_info = nodes.new("GeometryNodeObjectInfo")
    self_info.name = "G4 edge2 Model Transform"
    active_camera = nodes.new("GeometryNodeInputActiveCamera")
    camera_info = nodes.new("GeometryNodeObjectInfo")
    camera_info.name = "G4 edge2 Camera Transform"
    camera_data = nodes.new("GeometryNodeCameraInfo")
    camera_data.name = "G4 edge2 Camera Data"
    invert_camera = nodes.new("FunctionNodeInvertMatrix")
    invert_camera.name = "G4 edge2 Invert Camera"
    camera_model_matrix = nodes.new("FunctionNodeMatrixMultiply")
    camera_model_matrix.name = "G4 edge2 Camera Model Matrix"
    invert_camera_model = nodes.new("FunctionNodeInvertMatrix")
    invert_camera_model.name = "G4 edge2 Invert Camera Model"
    normal = nodes.new("GeometryNodeInputNormal")
    position = nodes.new("GeometryNodeInputPosition")
    view_position = nodes.new("FunctionNodeTransformPoint")
    view_position.name = "G4 edge2 View Position"
    depth_z = nodes.new("ShaderNodeSeparateXYZ")
    depth_abs = nodes.new("ShaderNodeMath")
    depth_abs.name = "G4 edge2 Absolute View Depth"
    depth_abs.operation = "ABSOLUTE"
    depth_max = nodes.new("ShaderNodeMath")
    depth_max.name = "G4 edge2 Depth Max"
    depth_max.operation = "MINIMUM"
    depth_max.inputs[1].default_value = 7.0
    depth_offset = nodes.new("ShaderNodeMath")
    depth_offset.name = "G4 edge2 Depth Offset"
    depth_offset.operation = "ADD"
    depth_offset.inputs[1].default_value = 0.1
    positive_max = nodes.new("ShaderNodeMath")
    positive_max.name = "G4 edge2 Positive Depth Mode"
    positive_max.operation = "GREATER_THAN"
    positive_max.inputs[1].default_value = 0.0
    depth_weighted = nodes.new("ShaderNodeMath")
    depth_weighted.name = "G4 edge2 Depth Select"
    depth_weighted.operation = "MULTIPLY"
    inverse_weight = nodes.new("ShaderNodeMath")
    inverse_weight.name = "G4 edge2 Depth Fallback Weight"
    inverse_weight.operation = "SUBTRACT"
    inverse_weight.inputs[0].default_value = 1.0
    depth_fallback = nodes.new("ShaderNodeMath")
    depth_fallback.name = "G4 edge2 Depth Fallback"
    depth_fallback.operation = "MULTIPLY"
    depth_fallback.inputs[1].default_value = 1.0
    depth_select = nodes.new("ShaderNodeMath")
    depth_select.name = "G4 edge2 Depth Branch"
    depth_select.operation = "ADD"
    projection_scale = nodes.new("FunctionNodeSeparateMatrix")
    projection_scale.name = "G4 edge2 Projection Matrix"
    projection_max = nodes.new("ShaderNodeMath")
    projection_max.name = "G4 edge2 Projection Scale"
    projection_max.operation = "MAXIMUM"
    projection_max.inputs[1].default_value = 1.0
    depth_normalize = nodes.new("ShaderNodeMath")
    depth_normalize.name = "G4 edge2 Depth Normalize"
    depth_normalize.operation = "DIVIDE"
    named_color = nodes.new("GeometryNodeInputNamedAttribute")
    named_color.data_type = "FLOAT_COLOR"
    named_color.inputs["Name"].default_value = "G4 Outline Parameters"
    blue = nodes.new("ShaderNodeVectorMath")
    blue.operation = "DOT_PRODUCT"
    blue.inputs[1].default_value = (0.0, 0.0, 1.0)
    scale = nodes.new("ShaderNodeMath")
    scale.name = "G4 edge2 Scale"
    scale.operation = "MULTIPLY"
    material_scale = nodes.new("ShaderNodeValue")
    material_scale.name = "G4 edge2 Material Scale"
    material_scale.outputs[0].default_value = 1.0
    material_weighted = nodes.new("ShaderNodeMath")
    material_weighted.name = "G4 edge2 Material Weight"
    material_weighted.operation = "MULTIPLY"
    # The native vertex shader applies COLOR.b * cb4[29].w * 0.5 *
    # depth_factor * u_edge2Scale * 0.01 along the normalized model-space
    # normal.  The event-light importer supplies cb4[29].w from edgeColor.a;
    # the neutral value remains 1.0 when no event profile is available.
    scale.inputs[1].default_value = 2.5 * 0.01
    vector_scale = nodes.new("ShaderNodeVectorMath")
    vector_scale.operation = "SCALE"
    set_material = nodes.new("GeometryNodeSetMaterial")
    set_material.inputs["Material"].default_value = material
    join = nodes.new("GeometryNodeJoinGeometry")

    geometry = input_node.outputs[geometry_in.identifier]
    links.new(self_object.outputs["Self Object"], self_info.inputs["Object"])
    links.new(active_camera.outputs["Active Camera"], camera_info.inputs["Object"])
    links.new(active_camera.outputs["Active Camera"], camera_data.inputs["Camera"])
    links.new(camera_info.outputs["Transform"], invert_camera.inputs["Matrix"])
    links.new(invert_camera.outputs["Matrix"], camera_model_matrix.inputs[0])
    links.new(self_info.outputs["Transform"], camera_model_matrix.inputs[1])
    camera_transform_input = camera_transform.inputs.get("Transform")
    if camera_transform_input is None:
        # Blender 4.5 exposes this socket but its collection lookup by name
        # returns None; in 5.x the named lookup works as expected.
        camera_transform_input = camera_transform.inputs[-1]
    restore_transform_input = restore_transform.inputs.get("Transform")
    if restore_transform_input is None:
        restore_transform_input = restore_transform.inputs[-1]
    links.new(camera_model_matrix.outputs["Matrix"], camera_transform_input)
    links.new(camera_model_matrix.outputs["Matrix"], invert_camera_model.inputs["Matrix"])
    links.new(invert_camera_model.outputs["Matrix"], restore_transform_input)
    # The native edge2 vertex shader adds the model-space normal displacement
    # before multiplying POSITION by the view/model matrix.  Applying this
    # after camera_transform would leave the normal in object space while the
    # geometry is already in camera space, which changes the outline whenever
    # the character or camera rotates.
    links.new(geometry, set_position.inputs["Geometry"])
    links.new(set_position.outputs["Geometry"], camera_transform.inputs["Geometry"])
    links.new(position.outputs["Position"], view_position.inputs["Vector"])
    links.new(camera_model_matrix.outputs["Matrix"], view_position.inputs["Transform"])
    links.new(view_position.outputs["Vector"], depth_z.inputs["Vector"])
    links.new(depth_z.outputs["Z"], depth_abs.inputs[0])
    links.new(depth_abs.outputs[0], depth_max.inputs[0])
    links.new(depth_max.outputs[0], depth_offset.inputs[0])
    links.new(depth_max.outputs[0], positive_max.inputs[0])
    links.new(positive_max.outputs[0], depth_weighted.inputs[0])
    links.new(depth_offset.outputs[0], depth_weighted.inputs[1])
    links.new(positive_max.outputs[0], inverse_weight.inputs[1])
    links.new(inverse_weight.outputs[0], depth_fallback.inputs[0])
    links.new(depth_weighted.outputs[0], depth_select.inputs[0])
    links.new(depth_fallback.outputs[0], depth_select.inputs[1])
    links.new(camera_data.outputs["Projection Matrix"], projection_scale.inputs[0])
    # cb1[25].y is the second-row/second-column projection term used by the
    # native shader.  Separate Matrix exposes columns first in Blender.
    links.new(projection_scale.outputs["Column 2 Row 2"], projection_max.inputs[0])
    links.new(depth_select.outputs[0], depth_normalize.inputs[0])
    links.new(projection_max.outputs[0], depth_normalize.inputs[1])
    links.new(normal.outputs["Normal"], vector_scale.inputs[0])
    links.new(named_color.outputs["Attribute"], blue.inputs[0])
    half_depth = nodes.new("ShaderNodeMath")
    half_depth.name = "G4 edge2 Half Depth"
    half_depth.operation = "MULTIPLY"
    half_depth.inputs[1].default_value = 0.5
    blue_depth = nodes.new("ShaderNodeMath")
    blue_depth.name = "G4 edge2 Color Depth"
    blue_depth.operation = "MULTIPLY"
    links.new(blue.outputs["Value"], blue_depth.inputs[0])
    links.new(depth_normalize.outputs[0], blue_depth.inputs[1])
    links.new(blue_depth.outputs[0], half_depth.inputs[0])
    links.new(half_depth.outputs[0], material_weighted.inputs[0])
    links.new(material_scale.outputs[0], material_weighted.inputs[1])
    links.new(material_weighted.outputs[0], scale.inputs[0])
    links.new(scale.outputs[0], vector_scale.inputs[3])
    links.new(vector_scale.outputs["Vector"], set_position.inputs["Offset"])
    links.new(camera_transform.outputs["Geometry"], set_material.inputs["Geometry"])
    links.new(set_material.outputs["Geometry"], restore_transform.inputs["Geometry"])
    links.new(geometry, join.inputs["Geometry"])
    links.new(restore_transform.outputs["Geometry"], join.inputs["Geometry"])
    links.new(join.outputs["Geometry"], output_node.inputs[geometry_out.identifier])
    group["g4_edge2_preview_schema"] = 5
    group["g4_edge2_scale_source"] = "edge2OutlineScale from native light profiles; default 2.5"
    group["g4_edge2_displacement_source"] = (
        "COLOR.b * cb4[29].w * depth_factor * 0.5 * u_edge2Scale * 0.01 * normal; "
        "depth_factor=(max>0 ? min(abs(viewDepth), max)+offset : 1) / max(cb1[25].y, 1)"
    )
    return group


def remove_edge2_preview(imported_names: set[str]) -> int:
    removed = 0
    for name in imported_names:
        obj = bpy.data.objects.get(name)
        if obj is None or obj.type != "MESH":
            continue
        modifier = obj.modifiers.get(EDGE2_PREVIEW_MODIFIER_NAME)
        if modifier is not None:
            obj.modifiers.remove(modifier)
            removed += 1
        obj.pop("g4_edge2_preview", None)
    return removed


def configure_edge2_preview(imported_names: set[str], debug: list[str] | None = None) -> int:
    group = edge2_preview_node_group()
    excluded = re.compile(
        r"(?:^|_)(?:eye|mouth|teeth|tongue|pupil|eyelash|nail|finger|digit)(?:_|$)",
        re.IGNORECASE,
    )
    configured = 0
    removed = 0
    for name in imported_names:
        obj = bpy.data.objects.get(name)
        if obj is None or obj.type != "MESH" or excluded.search(obj.name):
            continue
        attribute = obj.data.color_attributes.get("G4 Outline Parameters")
        values = [value.color[2] for value in attribute.data] if attribute is not None else []
        modifier = obj.modifiers.get(EDGE2_PREVIEW_MODIFIER_NAME)
        if not values or max(values) <= (1.0 / 255.0):
            if modifier is not None:
                obj.modifiers.remove(modifier)
                removed += 1
            obj.pop("g4_edge2_preview", None)
            continue
        if modifier is None:
            modifier = obj.modifiers.new(EDGE2_PREVIEW_MODIFIER_NAME, "NODES")
        modifier.node_group = group
        # edge2 is a render pass in the native pipeline.  Keeping the
        # expanded shell out of the viewport avoids the old double-outline
        # appearance while preserving the render reconstruction.
        modifier.show_viewport = False
        modifier.show_render = True
        obj["g4_edge2_preview"] = True
        configured += 1
    if debug is not None:
        debug.append(f"[outline] edge2 preview geometry={configured} removed={removed}")
    return configured


def configure_level5_outlines(
    imported_names: set[str],
    detailed: bool = False,
    debug: list[str] | None = None,
) -> bool:
    scene = bpy.context.scene
    view_layer = bpy.context.view_layer
    try:
        scene.render.use_freestyle = True
        outline_thickness = max(0.25, float(getattr(addon_preferences(), "outline_thickness", 1.65)))
        settings = view_layer.freestyle_settings
        for stale in tuple(settings.linesets):
            if stale.linestyle is None or stale.name == "LineSet":
                settings.linesets.remove(stale)
        line_set = settings.linesets.get("Level-5 G4 Outline")
        if line_set is None or line_set.linestyle is None:
            if line_set is not None:
                settings.linesets.remove(line_set)
            bpy.ops.scene.freestyle_lineset_add()
            line_set = settings.linesets.active
            line_set.name = "Level-5 G4 Outline"
        line_style = line_set.linestyle
        line_style.name = "Level-5 G4 Outline"
        source_collection = bpy.data.collections.get("Level-5 G4 Outline Sources")
        if source_collection is None:
            source_collection = bpy.data.collections.new("Level-5 G4 Outline Sources")
            scene.collection.children.link(source_collection)
        thin_collection = bpy.data.collections.get("Level-5 G4 Thin Outline Sources")
        if thin_collection is None:
            thin_collection = bpy.data.collections.new("Level-5 G4 Thin Outline Sources")
            scene.collection.children.link(thin_collection)
        detail_collection = bpy.data.collections.get("Level-5 G4 Internal Detail Sources")
        if detail_collection is None:
            detail_collection = bpy.data.collections.new("Level-5 G4 Internal Detail Sources")
            scene.collection.children.link(detail_collection)
        # These meshes must not receive the expanded edge2 shell: doing so
        # outlines the complete eye/mouth insert and produces a second halo.
        # They are still valid Freestyle detail sources below.
        shell_excluded = re.compile(
            r"(?:^|_)(?:eye|mouth|teeth|tongue|pupil|eyelash|nail|finger|digit)(?:_|$)",
            re.IGNORECASE,
        )
        marked_edges = 0
        for name in imported_names:
            obj = bpy.data.objects.get(name)
            if obj is None or obj.type != "MESH":
                continue
            is_detail_only = bool(shell_excluded.search(obj.name))
            attribute = obj.data.color_attributes.get("G4 Outline Parameters")
            blue_values = [value.color[2] for value in attribute.data] if attribute is not None else []
            # The exporter clears COLOR.b for a record whose native edge2
            # displacement is disabled.  Freestyle cannot express a
            # per-corner mask, but it can at least avoid creating a silhouette
            # for a record that is entirely opted out.
            if blue_values and max(blue_values) <= (1.0 / 255.0) and not is_detail_only:
                for collection in (source_collection, thin_collection, detail_collection):
                    if collection.objects.get(obj.name) is not None:
                        collection.objects.unlink(obj)
                continue
            blue = sum(blue_values) / len(blue_values) if blue_values else 0.5
            has_line_map = any(
                slot.material is not None and slot.material.get("g4_line_informative", False)
                for slot in obj.material_slots
            )
            collection = thin_collection if blue < 0.35 or has_line_map else source_collection
            if is_detail_only:
                collection = detail_collection
            for other_collection in (source_collection, thin_collection):
                if other_collection.objects.get(obj.name) is not None:
                    other_collection.objects.unlink(obj)
            if collection.objects.get(obj.name) is None:
                collection.objects.link(obj)
            if detail_collection.objects.get(obj.name) is None:
                detail_collection.objects.link(obj)
            if detailed:
                marked_edges += mark_level5_internal_edges(obj)
        line_set.select_by_collection = True
        line_set.select_by_edge_types = True
        line_set.collection = source_collection
        line_set.collection_negation = "INCLUSIVE"
        line_set.select_silhouette = False
        line_set.select_border = False
        line_set.select_crease = False
        line_set.select_material_boundary = False
        line_set.select_contour = True
        line_set.edge_type_combination = "OR"
        settings.crease_angle = math.radians(55.0)
        line_style.color = (0.018, 0.012, 0.018)
        line_style.thickness = outline_thickness
        line_style.caps = "ROUND"

        thin_set = settings.linesets.get("Level-5 G4 Thin Outline")
        if thin_collection.objects:
            if thin_set is None or thin_set.linestyle is None:
                if thin_set is not None:
                    settings.linesets.remove(thin_set)
                bpy.ops.scene.freestyle_lineset_add()
                thin_set = settings.linesets.active
                thin_set.name = "Level-5 G4 Thin Outline"
            thin_style = thin_set.linestyle
            thin_style.name = "Level-5 G4 Thin Outline"
            thin_set.select_by_collection = True
            thin_set.select_by_edge_types = True
            thin_set.collection = thin_collection
            thin_set.collection_negation = "INCLUSIVE"
            thin_set.select_silhouette = False
            thin_set.select_border = False
            thin_set.select_crease = False
            thin_set.select_material_boundary = False
            thin_set.select_contour = True
            thin_set.edge_type_combination = "OR"
            thin_style.color = (0.025, 0.016, 0.021)
            thin_style.thickness = outline_thickness * 0.70
            thin_style.caps = "ROUND"
        elif thin_set is not None:
            settings.linesets.remove(thin_set)

        detail_set = settings.linesets.get("Level-5 G4 Internal Detail")
        if marked_edges:
            if detail_set is None or detail_set.linestyle is None:
                if detail_set is not None:
                    settings.linesets.remove(detail_set)
                bpy.ops.scene.freestyle_lineset_add()
                detail_set = settings.linesets.active
                detail_set.name = "Level-5 G4 Internal Detail"
            detail_style = detail_set.linestyle
            detail_style.name = "Level-5 G4 Internal Detail"
            detail_set.select_by_collection = True
            detail_set.select_by_edge_types = True
            detail_set.collection = detail_collection
            detail_set.collection_negation = "INCLUSIVE"
            detail_set.select_silhouette = False
            detail_set.select_border = False
            detail_set.select_crease = False
            detail_set.select_material_boundary = False
            detail_set.select_contour = False
            detail_set.select_edge_mark = True
            detail_set.edge_type_combination = "OR"
            detail_style.color = (0.055, 0.025, 0.028)
            detail_style.thickness = outline_thickness
            detail_style.caps = "ROUND"
        elif detail_set is not None:
            settings.linesets.remove(detail_set)
    except (AttributeError, RuntimeError, TypeError):
        if debug is not None:
            debug.append("[outline] Freestyle is unavailable for the active render configuration")
        return False
    if debug is not None:
        mode = "filtered silhouette with viewport depth/normal detail" if detailed else "filtered silhouette"
        debug.append(f"[outline] render lines use {mode}; marked internal edges={marked_edges}")
    return True


def configure_game_outlines(imported_names, debug=None):
    scene = bpy.context.scene
    remove_edge2_preview(imported_names)
    settings = getattr(bpy.context.view_layer, "freestyle_settings", None)
    if settings is not None:
        for line_set in tuple(settings.linesets):
            if line_set.name in {"Level-5 G4 Outline", "Level-5 G4 Thin Outline", "Level-5 G4 Internal Detail"}:
                settings.linesets.remove(line_set)
        if not settings.linesets:
            scene.render.use_freestyle = False
    width = float(getattr(addon_preferences(), "outline_thickness", 1.65)) / 1.65
    configured = configure_screen_outline(scene, bpy.context.view_layer, width)
    enabled = bool(getattr(addon_preferences(), "viewport_outlines", False))
    viewport_outline.configure(scene, enabled, width)
    configure_viewport_outlines(imported_names, False, debug)
    if debug is not None:
        debug.append(f"[outline] screen-space character render={configured}; viewport surface outlines={enabled}")
    return configured


def refresh_existing_level5_outlines(mode: str | None = None) -> bool:
    view_layer = bpy.context.view_layer
    scene = bpy.context.scene
    if view_layer is None or scene is None:
        return False
    if mode is None:
        mode = getattr(addon_preferences(), "outline_mode", "SCREEN")
    if mode in {"SCREEN", "HULL"}:
        return configure_game_outlines({obj.name for obj in scene.objects if obj.type == "MESH"})
    remove_screen_outline(scene)
    viewport_outline.configure(scene, False, 1.0)
    settings = getattr(view_layer, "freestyle_settings", None)
    if settings is None:
        return False
    managed = {
        "Level-5 G4 Outline",
        "Level-5 G4 Thin Outline",
        "Level-5 G4 Internal Detail",
    }
    has_level5_lines = any(line_set.name in managed for line_set in settings.linesets)
    if not has_level5_lines:
        if mode == "OFF":
            names = {
                obj.name for obj in bpy.data.objects
                if obj.type == "MESH" and obj.get("g4_edge2_preview")
            }
            remove_edge2_preview(names)
            return False
        names = {
            obj.name for obj in bpy.data.objects
            if obj.type == "MESH" and obj.get("g4_viewport_outline") == "SCREEN_SPACE"
        }
        if not names:
            return False
        configured = configure_level5_outlines(names, detailed=False)
        remove_edge2_preview(names)
        return configured
    if mode == "OFF":
        for line_set in tuple(settings.linesets):
            if line_set.name in managed:
                settings.linesets.remove(line_set)
        if not settings.linesets:
            scene.render.use_freestyle = False
        names = {
            obj.name for obj in bpy.data.objects
            if obj.type == "MESH" and obj.get("g4_edge2_preview")
        }
        remove_edge2_preview(names)
        return True

    names: set[str] = set()
    for collection_name in (
        "Level-5 G4 Outline Sources",
        "Level-5 G4 Thin Outline Sources",
        "Level-5 G4 Internal Detail Sources",
    ):
        collection = bpy.data.collections.get(collection_name)
        if collection is not None:
            names.update(obj.name for obj in collection.objects if obj.type == "MESH")
    if not names:
        return False
    configured = configure_level5_outlines(names, detailed=False)
    remove_edge2_preview(names)
    return configured


@persistent
def refresh_level5_outlines_on_load(_unused) -> None:
    viewport_outline.unregister()
    g4_animation_addon.migrate_event_light_visibility(bpy.context.scene)
    g4_animation_addon.configure_event_camera_clipping()
    from .shading.effect_nodes import disable_effect_transparent_shadows
    from .shading.character_lighting import optimize_event_lighting
    from .shading.effect_animation import optimize_effect_animation
    from .shading.effect_visibility import configure_effect_opacity_culling
    disable_effect_transparent_shadows(bpy.data.materials)
    for scene in bpy.data.scenes:
        optimize_event_lighting(scene)
        optimize_effect_animation(scene)
        configure_effect_opacity_culling(scene)
    if bpy.data.node_groups.get("Level-5 Character Parameters") is not None:
        character_parameter_node_group()
        for material in bpy.data.materials:
            connect_character_parameter_material(material)
    refresh_existing_level5_outlines()

    for scene in bpy.data.scenes:
        props = getattr(scene, "level5_g4_port", None)
        if props is not None:
            viewport_outline.configure_authored(scene, props.preview_authored_outlines)


def configure_viewport_outlines(
    imported_names: set[str],
    detailed: bool = False,
    debug: list[str] | None = None,
) -> int:
    """Enable Blender's screen-space object outline without duplicating geometry."""
    for name in imported_names:
        obj = bpy.data.objects.get(name)
        if obj is not None and obj.type == "MESH":
            obj["g4_viewport_outline"] = "SCREEN_SPACE"

    configured = 0
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type != "VIEW_3D":
                    continue
                space.shading.show_object_outline = bool(getattr(addon_preferences(), "viewport_outlines", False))
                space.shading.object_outline_color = (0.018, 0.012, 0.018)
                if detailed:
                    space.shading.show_cavity = True
                    space.shading.cavity_type = "BOTH"
                    space.shading.cavity_ridge_factor = 1.0
                    space.shading.cavity_valley_factor = 1.0
                configured += 1
    if debug is not None:
        detail = " with cavity detail" if detailed else ""
        debug.append(f"[outline] non-destructive viewport spaces={configured}{detail}")
    return configured


def preserve_outline_vertex_parameters(imported_names: set[str], debug: list[str] | None = None) -> int:
    preserved = 0
    for name in imported_names:
        obj = bpy.data.objects.get(name)
        if obj is None or obj.type != "MESH" or not obj.data.color_attributes:
            continue
        attribute = obj.data.color_attributes.active_color or obj.data.color_attributes[0]
        attribute.name = "G4 Outline Parameters"
        obj["g4_outline_vertex_parameters"] = attribute.name
        preserved += 1
    if debug is not None:
        debug.append(f"[outline] preserved vertex parameter meshes={preserved}")
    return preserved


def pack_images(paths_before: set[str], texture_paths: set[str], enabled: bool) -> None:
    if not enabled:
        return
    for image in bpy.data.images:
        filepath = bpy.path.abspath(image.filepath) if image.filepath else ""
        filepath = str(Path(filepath).resolve()) if filepath else ""
        if filepath in paths_before and filepath not in texture_paths:
            continue
        if not filepath or not Path(filepath).exists():
            continue
        try:
            if not image.has_data:
                image.reload()
            image.pack()
        except RuntimeError:
            continue


def cleanup_generated_files(summary: dict, enabled: bool) -> None:
    if not enabled:
        return
    generated = [Path(value) for key in ("dae", "native_mesh", "report") if (value := summary.get(key))]
    for file_path in generated:
        if file_path.is_file():
            file_path.unlink()

    texture_dirs = {Path(path).parent for path in summary.get("textures", [])}
    for directory in sorted(texture_dirs, key=lambda item: len(item.parts), reverse=True):
        if directory.exists():
            shutil.rmtree(directory, ignore_errors=True)


def discard_secondary_lods(imported_names: set[str]) -> int:
    removed = 0
    for object_name in tuple(imported_names):
        obj = bpy.data.objects.get(object_name)
        if obj is None or obj.type != "MESH" or not re.search(r"_LOD[1-9](?:\.\d+)?$", obj.name, re.IGNORECASE):
            continue
        imported_names.discard(object_name)
        bpy.data.objects.remove(obj, do_unlink=True)
        removed += 1
    return removed


def import_g4_model(
    path: Path,
    prefs: G4ImporterPreferences,
    create_report_text: bool,
    target_armature=None,
    apply_styling: bool | None = None,
    event_effects: bool = False,
    event_effect_cut: str = "",
) -> tuple[dict, set[str]]:
    if apply_styling is None:
        apply_styling = is_character_model(path)
    debug = [f"[import] input={path}"]
    append_import_trace("import.begin", path=path, target=getattr(target_armature, "name", "none"))
    if target_armature is not None and target_armature.type == "ARMATURE":
        debug.append(
            f"[target-armature] name={target_armature.name} "
            f"bones={len(target_armature.data.bones)} "
            f"first={list(target_armature.data.bones.keys())[:16]}"
        )
    images_before = image_paths()
    summary = run_exporter(str(path), prefs, target_armature)
    append_import_trace(
        "import.exporter",
        model=summary.get("resolved_model"),
        native_mesh=summary.get("native_mesh"),
        skeleton=summary.get("skeleton_source"),
    )
    debug.append(f"[exporter] resolved={summary.get('resolved_model')}")
    debug.append(f"[exporter] native_mesh={summary.get('native_mesh')}")
    debug.append(f"[exporter] skeleton_source={summary.get('skeleton_source')}")
    debug.append(f"[exporter] textures={len(summary.get('textures', []))} materials={len(summary.get('materials', {}))}")
    debug.append(f"[exporter] texture_sources={summary.get('texture_sources', [])}")
    native_value = summary.get("native_mesh")
    native_path = Path(native_value).resolve() if native_value else None
    if native_path is not None and native_path.is_file():
        imported_names = import_native_g4_mesh(
            native_path,
            custom_normals=apply_styling or bool({"effect", "map"} & {part.lower() for part in path.parts}),
            target_armature=target_armature,
        )
        import_method = "native"
    else:
        raise RuntimeError(f"Native G4 mesh payload was not generated: {summary.get('native_mesh')}")
    preserve_outline_vertex_parameters(imported_names, debug)
    removed_lods = discard_secondary_lods(imported_names)
    debug.append(f"[geometry] method={import_method} imported_objects={sorted(imported_names)}")
    append_import_trace("import.geometry", method=import_method, objects=sorted(imported_names))
    debug.append(f"[geometry] secondary_lods_removed={removed_lods}")
    orientation = apply_g4_bone_orientation(
        imported_names,
        summary,
        getattr(prefs, "apply_bone_orientation", True),
    )
    summary["bone_orientation_import"] = orientation
    debug.append(f"[armature] bone_orientation={orientation}")
    compact_skeleton_summary(summary)
    collapse_duplicate_materials(imported_names)
    apply_material_texture_variants(summary, debug, imported_names)
    if 'map' in {part.casefold() for part in path.parts}:
        from .shading.map_environment import configure_native_map_environment
        if configure_native_map_environment(bpy.context.scene, path):
            debug.append('[map] native base-weather sun and ambient loaded')
    map_names = apply_native_map_materials(imported_names, summary, path, debug)
    styled_names = imported_names - map_names
    outline_mode = getattr(prefs, "outline_mode", "SCREEN") if apply_styling else "OFF"
    apply_auxiliary_textures_to_imported_materials(
        imported_names,
        summary,
        debug,
        apply_styling=apply_styling,
    )
    if "effect" in {part.lower() for part in path.parts}:
        from .shading.effect_nodes import build_static_effect_material

        records = {record["name"]: record for record in summary.get("material_records", [])}
        materials = {
            slot.material for name in imported_names
            if (obj := bpy.data.objects.get(name)) is not None
            for slot in obj.material_slots if slot.material is not None
        }
        converted = 0
        for material in materials:
            record = records.get(blender_base_name(material.name))
            if record is not None and record.get("texture_ref_count", 0) >= 2:
                missing_uv = any(
                    obj.type == "MESH" and any(f"UVMap{channel}" not in obj.data.uv_layers
                                              for channel in range(1, record["texture_ref_count"]))
                    for name in imported_names if (obj := bpy.data.objects.get(name)) is not None
                    if any(slot.material == material for slot in obj.material_slots)
                )
                if missing_uv:
                    debug.append(f"[effects] {material.name}: required UV channel unavailable")
                    continue
            if record is not None and build_static_effect_material(material, record):
                converted += 1
        debug.append(f"[effects] static texture preview materials={converted}/{len(materials)}")
        effect_source = path.with_suffix(".objbin")
        if event_effects and converted and effect_source.is_file():
            from .shading.effect_animation import (
                animate_effect_uv_loops,
            )

            try:
                curves = animate_effect_uv_loops(
                    effect_source, list(materials), bpy.context.scene, bpy.context.scene.frame_start
                )
                debug.append(f"[effects] animated UV loop curves={curves}")
            except (OSError, ValueError) as error:
                debug.append(f"[effects] Effect animation unavailable: {error}")
        if event_effects:
            from .shading.effect_animation import animate_effect_geometry_phases, animate_effect_material_phases, animate_event_texture_clip

            try:
                curves = animate_effect_material_phases(path, list(materials), bpy.context.scene, event_effect_cut)
                debug.append(f"[effects] animated color curves={curves}")
                curves = animate_event_texture_clip(path, list(materials), records, bpy.context.scene, event_effect_cut)
                debug.append(f"[effects] animated event UV curves={curves}")
                from .shading.effect_animation import optimize_effect_animation
                optimized = optimize_effect_animation(bpy.context.scene)
                debug.append(f"[effects] optimized material actions={optimized}")
            except (OSError, ValueError) as error:
                debug.append(f"[effects] Effect color animation unavailable: {error}")

            armatures = [obj for name in imported_names if (obj := bpy.data.objects.get(name)) is not None
                         and obj.type == "ARMATURE"]
            if len(armatures) == 1:
                try:
                    strips = animate_effect_geometry_phases(path, armatures[0], bpy.context.scene, event_effect_cut)
                    debug.append(f"[effects] animated geometry strips={strips}")
                except (OSError, ValueError) as error:
                    debug.append(f"[effects] Effect geometry animation unavailable: {error}")
        from .shading.particle_nodes import build_particle_geometry

        for name in imported_names:
            obj = bpy.data.objects.get(name)
            if obj is None or obj.type != 'MESH' or len(obj.data.materials) != 1:
                continue
            material = obj.data.materials[0]
            record = records.get(blender_base_name(material.name)) if material else None
            if event_effects and record is not None and build_particle_geometry(obj, record, bpy.context.scene):
                from .shading.effect_animation import animate_particle_texture_clock

                curves = animate_particle_texture_clock(path, obj, record, bpy.context.scene, event_effect_cut)
                clock = 'native G4TP' if curves else 'explicit preview range'
                debug.append(f'[effects] {obj.name}: particle geometry with {clock}')
    if apply_styling and styled_names:
        modifier_count = configure_character_parameter_modifiers(styled_names, force_character=True)
        debug.append(f"[character-controls] geometry-node modifiers={modifier_count}")
    if apply_styling:
        configure_character_color_management(debug)
    if apply_styling and styled_names:
        if outline_mode == "SCREEN":
            configure_game_outlines(styled_names, debug)
        elif outline_mode != "OFF":
            remove_screen_outline(bpy.context.scene)
            configure_level5_outlines(styled_names, False, debug)
            configure_viewport_outlines(styled_names, False, debug)
            remove_edge2_preview(styled_names)
        else:
            remove_screen_outline(bpy.context.scene)
            remove_edge2_preview(styled_names)
        if outline_mode == "SCREEN":
            debug.append("[outline] character screen-space composition enabled")
        elif outline_mode == "SIMPLE":
            debug.append("[outline] simple viewport silhouette; geometry left unchanged")
        else:
            debug.append("[outline] disabled")
    else:
        debug.append("[styling] using classic material mapping without toon shader or outlines")
    configure_environment_cubemap(summary, debug)
    texture_paths = {str(Path(path).resolve()) for path in summary.get("textures", [])}
    pack_images(images_before, texture_paths, getattr(prefs, "pack_imported_textures", True))
    write_debug_log(summary, debug)
    if create_report_text:
        make_report_text(summary)
        make_debug_text(summary, debug)
    if target_armature is None and is_character_model(path):
        for object_name in imported_names:
            obj = bpy.data.objects.get(object_name)
            if obj is not None and obj.type == "ARMATURE":
                obj["g4_character_model_source"] = str(path)
                skeleton_source = str(summary.get("skeleton_source") or "")
                if skeleton_source:
                    obj["g4_character_skeleton_source"] = skeleton_source
    mark_native_roundtrip_objects(imported_names, path)
    cleanup_generated_files(summary, getattr(prefs, "cleanup_import_cache", True))
    append_import_trace("import.complete", path=path, objects=sorted(imported_names))
    return summary, imported_names


def model_data_roots(path: Path, prefs: G4ImporterPreferences) -> list[Path]:
    roots = []
    parts = path.parts
    for index in range(len(parts) - 1):
        if parts[index] == "common" and parts[index + 1] in {"chr", "chr_face"}:
            roots.append(Path(*parts[:index]))
            break
    for parent in (path, *path.parents):
        if parent.name.casefold() == "data" and (parent / "common").is_dir():
            roots.append(parent)
            break
    # A model's sibling data is authoritative for custom parts; the configured
    # dump remains a fallback for shared tables and native assets.
    configured = bpy.path.abspath(getattr(prefs, "raw_data_root", "") or "")
    if configured:
        roots.append(Path(configured))
    return list(dict.fromkeys(root.resolve() for root in roots if root.is_dir()))


def character_skin_color_from_model(
    model_path: Path,
    prefs: G4ImporterPreferences,
) -> tuple[float, float, float, float] | None:
    """Resolve CHARA_MODEL_INFO[16] for a selected character model."""
    path = Path(model_path).resolve()
    cache_key = (path, str(getattr(prefs, "raw_data_root", "") or ""))
    if cache_key in CHARACTER_SKIN_COLOR_CACHE:
        return CHARACTER_SKIN_COLOR_CACHE[cache_key]

    def packed_color(value) -> tuple[float, float, float, float] | None:
        if not isinstance(value, int):
            return None
        packed = value & 0xFFFFFFFF
        if packed == 0:
            return None
        return tuple(((packed >> shift) & 0xFF) / 255.0 for shift in (24, 16, 8, 0))

    def row_values(entry) -> list[object]:
        return [value.value for value in entry.values]

    def model_relative_key(data_root: Path) -> str:
        character_root = (data_root / "common" / "chr").resolve()
        try:
            return path.relative_to(character_root).as_posix().casefold()
        except ValueError:
            return ""

    def model_tables(data_root: Path) -> list[tuple[object, list[object]]]:
        character_root = data_root / "common" / "gamedata" / "character"
        tables = []
        for table_path in sorted(character_root.glob("chara_model_*.cfg.bin")):
            try:
                document = parse_cfgbin_file(table_path)
            except (OSError, ValueError):
                continue
            if not isinstance(document, CfgBinDocument):
                continue
            tables.extend(
                (entry, row_values(entry))
                for entry in document.entries
                if entry.name == "CHARA_MODEL_INFO" and len(entry.values) > 16
            )
        return tables

    resolved = None
    for data_root in model_data_roots(path, prefs):
        rows = model_tables(data_root)
        relative_key = model_relative_key(data_root)
        for _entry, values in rows:
            declared = str(values[10] or "").replace("\\", "/").lstrip("/").casefold() if len(values) > 10 else ""
            if relative_key and declared == relative_key:
                resolved = packed_color(values[16])
                if resolved is not None:
                    break
        if resolved is not None:
            break

        stem = path.stem.casefold()
        for _entry, values in rows:
            declared = str(values[10] or "").replace("\\", "/").casefold() if len(values) > 10 else ""
            if declared and Path(declared).stem.casefold() == stem:
                resolved = packed_color(values[16])
                if resolved is not None:
                    break
        if resolved is not None:
            break

        base_path = data_root / "common" / "gamedata" / "character"
        base_rows = []
        for table_path in sorted(base_path.glob("chara_base_*.cfg.bin")):
            try:
                document = parse_cfgbin_file(table_path)
            except (OSError, ValueError):
                continue
            if not isinstance(document, CfgBinDocument):
                continue
            base_rows.extend(
                row_values(entry)
                for entry in document.entries
                if entry.name == "CHARA_BASE_INFO" and len(entry.values) > 6
            )
        base = next(
            (values for values in base_rows if str(values[1] or "").casefold() == path.stem.casefold()),
            None,
        )
        if base is not None:
            model_id = base[6]
            resolved = next(
                (packed_color(values[16]) for _entry, values in rows if values[0] == model_id),
                None,
            )
            if resolved is not None:
                break

    CHARACTER_SKIN_COLOR_CACHE[cache_key] = resolved
    return resolved


def load_model_lookup(prefs: G4ImporterPreferences) -> dict:
    lookup_path = resolve_chara_model_lookup(prefs)
    if lookup_path is None:
        return {}
    try:
        return json.loads(lookup_path.read_text(encoding="utf-8")).get("models") or {}
    except (OSError, json.JSONDecodeError):
        return {}


def model_lookup_candidates(path: Path, prefs: G4ImporterPreferences) -> list[str]:
    candidates: list[str] = []

    def add(relative: Path) -> None:
        normalized = relative.as_posix().replace("\\", "/")
        if not normalized:
            return
        variants = [Path(normalized)]
        parts = variants[0].parts
        if parts and parts[0] == "chr_face":
            variants.append(Path("_face", *parts[1:]))
        elif len(parts) >= 2 and parts[0] == "chr" and parts[1] == "_face":
            variants.append(Path(*parts[1:]))
        for variant in variants:
            candidates.append(variant.with_suffix(".g4md").as_posix())
            candidates.append(variant.with_suffix(".objbin").as_posix())

    for data_root in model_data_roots(path, prefs):
        try:
            relative = path.resolve().relative_to(data_root).as_posix()
        except ValueError:
            continue
        parts = Path(relative).parts
        if parts and parts[0] in {"common", "dx11", "nx"}:
            add(Path(*parts[1:]))
        if len(parts) >= 2 and parts[0] in {"common", "dx11", "nx"} and parts[1] == "chr":
            add(Path(*parts[2:]))
        if len(parts) >= 2 and parts[0] in {"common", "dx11", "nx"} and parts[1] == "chr_face":
            add(Path("chr_face", *parts[2:]))
            add(Path("_face", *parts[2:]))
    parts = path.parts
    for index in range(len(parts) - 1):
        if parts[index] in {"common", "dx11", "nx"}:
            add(Path(*parts[index + 1:]))
        if parts[index:index + 2] == ("common", "chr"):
            add(Path(*parts[index + 2:]))
        if parts[index:index + 2] == ("common", "chr_face"):
            add(Path("chr_face", *parts[index + 2:]))
            add(Path("_face", *parts[index + 2:]))
    add(Path(path.name))

    unique: list[str] = []
    seen = set()
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            unique.append(candidate)
    return unique


def lookup_model_row(path: Path, prefs: G4ImporterPreferences, models: dict | None = None) -> dict | None:
    models = load_model_lookup(prefs) if models is None else models
    for candidate in model_lookup_candidates(path, prefs):
        row = models.get(candidate)
        if row:
            return row
    return None


def body_stem_from_row(row: dict | None) -> str | None:
    body_path = str((row or {}).get("body_path") or "").replace("\\", "/")
    match = re.search(r"(?:^|/)(c\d{6,8})(?:\.objbin)?$", body_path, re.IGNORECASE)
    return match.group(1).lower() if match else None


def lookup_body_stem_for_identifier(identifier: str, models: dict) -> str | None:
    identifier = identifier.lower()
    rows = (
        row
        for model_path, row in models.items()
        if Path(model_path).stem.lower() == identifier
    )
    return next((stem for row in rows if (stem := body_stem_from_row(row))), None)


def lookup_body_stem(path: Path, prefs: G4ImporterPreferences, models: dict | None = None) -> str | None:
    models = load_model_lookup(prefs) if models is None else models
    return body_stem_from_row(lookup_model_row(path, prefs, models))


def body_profile_from_chara_model(path: Path, prefs: G4ImporterPreferences) -> int | None:
    """Return the declared editable-body profile used by a character head."""
    row = lookup_model_row(path, prefs)
    if row is None:
        return None
    try:
        return int(row.get("body_profile"))
    except (TypeError, ValueError):
        pass

    try:
        body_id = int(row.get("body_id"))
    except (TypeError, ValueError):
        return None
    config_path = Path(bpy.path.abspath(getattr(prefs, "chara_model_xml", "") or ""))
    if not config_path.is_file():
        return None
    profiles = CHARACTER_BODY_PROFILE_CACHE.get(config_path)
    if profiles is None:
        profiles = {}
        try:
            text = config_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        for entry in re.finditer(
            r'<entry index="\d+" name="CHARA_BODY_INFO">\s*<values>(.*?)</values>',
            text,
            re.DOTALL,
        ):
            values = {
                int(index): value
                for index, value in re.findall(
                    r'<value index="(\d+)" type="(?:Integer|Unsigned Integer)">([^<]+)</value>',
                    entry.group(1),
                )
            }
            try:
                profiles[int(values[0])] = int(values.get(4, ""))
            except (KeyError, ValueError):
                continue
        CHARACTER_BODY_PROFILE_CACHE[config_path] = profiles
    return profiles.get(body_id)


def body_mesh_profile_from_chara_model(path: Path, prefs: G4ImporterPreferences) -> int | None:
    row = lookup_model_row(path, prefs)
    if row is None:
        return None
    try:
        return int(row.get("body_mesh_profile"))
    except (TypeError, ValueError):
        pass
    try:
        body_id = int(row.get("body_id"))
    except (TypeError, ValueError):
        return None
    config_path = Path(bpy.path.abspath(getattr(prefs, "chara_model_xml", "") or ""))
    if not config_path.is_file():
        return None
    profiles = CHARACTER_BODY_MESH_PROFILE_CACHE.get(config_path)
    if profiles is None:
        profiles = {}
        try:
            text = config_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        for entry in re.finditer(
            r'<entry index="\d+" name="CHARA_BODY_INFO">\s*<values>(.*?)</values>',
            text,
            re.DOTALL,
        ):
            values = {
                int(index): value
                for index, value in re.findall(
                    r'<value index="(\d+)" type="(?:Integer|Unsigned Integer)">([^<]+)</value>',
                    entry.group(1),
                )
            }
            try:
                profiles[int(values[0])] = int(values[6])
            except (KeyError, ValueError):
                continue
        CHARACTER_BODY_MESH_PROFILE_CACHE[config_path] = profiles
    return profiles.get(body_id)


def declared_body_variant_for_character(body_path: Path, model_path: Path, prefs: G4ImporterPreferences) -> Path:
    """Select the CFG-declared body-profile variant of a modular uniform.

    G4 clothing families store compatible meshes side by side (for example
    u000101, u000103 and u000105).  Their trailing number is not a cosmetic
    choice: CHARA_PARTS_CLOTHES_INFO field 2 identifies the body profile.  A
    direct import of the profile-0 mesh on c000201/c000301 has valid weights,
    but its vertices are authored for different rest-bone positions.
    """
    profile = body_profile_from_chara_model(model_path, prefs)
    if profile is None or not re.fullmatch(r"(?:u|s|sk|g|m|n)\d{6,8}", body_path.stem, re.IGNORECASE):
        return body_path
    for data_root in model_data_roots(body_path, prefs):
        try:
            relative = body_path.resolve().relative_to(data_root / "common" / "chr").as_posix().lower()
        except ValueError:
            continue
        config_paths = sorted(
            set((data_root / "common" / "gamedata" / "character").glob("chara_parts*.cfg.bin"))
            | set((data_root / "common" / "gamedata" / "character").glob("chara_parts*.cfg.bin.xml"))
        )
        for config_path in config_paths:
            variants = CHARACTER_PART_BODY_VARIANT_CACHE.get(config_path)
            if variants is None:
                variants = {}
                for _, values in character_part_info_rows(config_path):
                    strings = {
                        index: value
                        for index, value in enumerate(values)
                        if isinstance(value, str) and value.endswith(".g4md")
                    }
                    try:
                        candidate_profile = int(values[2])
                    except (IndexError, TypeError, ValueError):
                        continue
                    for candidate in strings.values():
                        if not candidate.startswith("_uniform/") or not candidate.endswith(".g4md"):
                            continue
                        candidate_path = Path(candidate)
                        if not re.fullmatch(r"(?:u|s|sk|g|m|n)\d{6,8}", candidate_path.stem, re.IGNORECASE):
                            continue
                        key = (candidate_path.parent.as_posix(), candidate_path.stem[:-2].lower())
                        profile_variants = variants.setdefault(key, {})
                        expected_suffix = f"{candidate_profile + 1:02d}"
                        if candidate_path.stem.endswith(expected_suffix):
                            profile_variants[candidate_profile] = candidate
                        else:
                            profile_variants.setdefault(candidate_profile, candidate)
                CHARACTER_PART_BODY_VARIANT_CACHE[config_path] = variants
            source = Path(relative)
            key = (source.parent.as_posix(), source.stem[:-2].lower())
            declared = variants.get(key, {}).get(profile)
            if declared is None:
                mesh_profile = body_mesh_profile_from_chara_model(model_path, prefs)
                if mesh_profile is not None:
                    declared = variants.get(key, {}).get(mesh_profile)
            if declared:
                candidate = data_root / "common" / "chr" / declared
                if candidate.is_file():
                    return candidate
        if body_path.stem.lower().startswith("s"):
            null_shoes = data_root / "common" / "chr" / "_uniform" / "s000001" / "s000001.g4md"
            if null_shoes.is_file():
                return null_shoes
    return body_path


def find_character_part(
    path: Path,
    prefix: str,
    prefs: G4ImporterPreferences,
    character_part_stem: str = "",
) -> Path | None:
    match = re.fullmatch(r"c(\d{6,8})", path.stem, re.IGNORECASE)
    if match is None:
        return None
    stems = []
    models = load_model_lookup(prefs)
    override = re.fullmatch(r"c(\d{6,8})", character_part_stem, re.IGNORECASE)
    if override:
        override_body = lookup_body_stem_for_identifier(override.group(0), models)
        if override_body:
            stems.append(f"{prefix}{override_body[1:]}")
        stems.append(f"{prefix}{override.group(1)}")
    stems.append(f"{prefix}{match.group(1)}")
    body_stem = lookup_body_stem(path, prefs, models)
    if body_stem:
        stems.append(f"{prefix}{body_stem[1:]}")
    for data_root in model_data_roots(path, prefs):
        uniform_root = data_root / "common" / "chr" / "_uniform"
        for stem in dict.fromkeys(stems):
            for extension in (".g4pkm", ".g4md"):
                candidate = uniform_root / stem / f"{stem}{extension}"
                if candidate.is_file():
                    return candidate
    return None


def is_modular_character_part(path: Path) -> bool:
    """Whether a standalone import can safely bind to the selected character rig."""
    return re.fullmatch(r"(?:u|s|sk|g|m|n)\d{6,8}", path.stem, re.IGNORECASE) is not None


def attach_part_to_armature(
    path: Path,
    target_armature,
    prefs: G4ImporterPreferences,
    create_report_text: bool,
    preserve_part_armatures: bool = False,
) -> int:
    append_import_trace("attach.begin", path=path, target=target_armature.name)
    _, imported_names = import_g4_model(
        path,
        prefs,
        create_report_text,
        target_armature=target_armature,
        apply_styling=True,
    )
    imported_objects = [bpy.data.objects.get(name) for name in imported_names]
    imported_objects = [obj for obj in imported_objects if obj is not None]
    part_armatures = {obj for obj in imported_objects if obj.type == "ARMATURE" and obj != target_armature}

    attached = 0
    for obj in imported_objects:
        if obj.type != "MESH":
            continue
        armature_modifiers = [modifier for modifier in obj.modifiers if modifier.type == "ARMATURE"]
        if not armature_modifiers:
            append_import_trace("attach.invalid_mesh", path=path, mesh=obj.name, reason="missing_armature_modifier")
            raise RuntimeError(f"Character part mesh has no armature modifier: {path}::{obj.name}")
        # The Collada import may create a private skeleton for a part even
        # when a target rig was supplied.  Parts must never retain that
        # skeleton: its matching bone names otherwise make the Outliner look
        # plausible while the meshes ignore the actor's animated rig.
        for modifier in armature_modifiers:
            modifier.object = target_armature
        if obj.parent != target_armature:
            obj.parent = target_armature
            obj.matrix_parent_inverse = Matrix.Identity(4)
            obj.matrix_basis = Matrix.Identity(4)
        obj["g4_character_part_source"] = str(path)
        obj["g4_character_part_group_remaps"] = 0
        obj["g4_character_part_actor"] = target_armature.name
        obj["g4_character_part_preserve_armature"] = False
        attached += 1

    for source_armature in part_armatures:
        bpy.data.objects.remove(source_armature, do_unlink=True)
    if attached == 0:
        append_import_trace("attach.failed", path=path, target=target_armature.name, reason="no_meshes")
        raise RuntimeError(f"No mesh was imported for character part: {path}")
    append_import_trace("attach.complete", path=path, target=target_armature.name, meshes=attached)
    return attached


def declared_accessory_part_for_body(body_path: Path, prefs: G4ImporterPreferences) -> Path | None:
    for data_root in model_data_roots(body_path, prefs):
        try:
            relative = body_path.resolve().relative_to(data_root / "common" / "chr").with_suffix(".g4md").as_posix().lower()
        except ValueError:
            continue
        config_paths = sorted(
            set((data_root / "common" / "gamedata" / "character").glob("chara_parts*.cfg.bin"))
            | set((data_root / "common" / "gamedata" / "character").glob("chara_parts*.cfg.bin.xml"))
        )
        for config_path in config_paths:
            lookup = CHARACTER_PART_ACCESSORY_CACHE.get(config_path)
            if lookup is None:
                lookup = {}
                for name, values in character_part_info_rows(config_path):
                    if name != "CHARA_PARTS_CLOTHES_INFO" or len(values) < 7:
                        continue
                    source, accessory = values[0], values[6]
                    if not isinstance(source, str) or not isinstance(accessory, str):
                        continue
                    source = source.replace("\\", "/")
                    accessory = accessory.replace("\\", "/")
                    if source.lower().startswith("_uniform/") and accessory.lower().startswith("_uniform/"):
                        lookup.setdefault(Path(source.lower()).with_suffix(".g4md").as_posix(), accessory)
                CHARACTER_PART_ACCESSORY_CACHE[config_path] = lookup
            declared = lookup.get(relative)
            if declared:
                candidate = data_root / "common" / "chr" / declared
                for path in (candidate, candidate.with_suffix(".g4pkm")):
                    if path.is_file():
                        return path
    return None


def find_accessory_part_for_body(body_path: Path, prefs: G4ImporterPreferences) -> Path | None:
    declared = declared_accessory_part_for_body(body_path, prefs)
    if declared is not None:
        return declared
    match = re.fullmatch(r"u(\d{6,8})", body_path.stem, re.IGNORECASE)
    if match is None:
        return None
    stem = f"sk{match.group(1)}"
    uniform_root = body_path.parent.parent
    for extension in (".g4pkm", ".g4md"):
        candidate = uniform_root / stem / f"{stem}{extension}"
        if candidate.is_file():
            return candidate
    return None


def find_missing_hands(body: Path, accessory: Path, target_armature) -> Path | None:
    body_variant = re.fullmatch(r"u(\d{4,6})(\d{2})", body.stem, re.IGNORECASE)
    family = re.fullmatch(r"u\d{4,6}01", body.parent.name, re.IGNORECASE)
    if body_variant is None or family is None:
        return None
    fingers = {
        zlib.crc32(bone.name.encode("utf-8"))
        for bone in target_armature.data.bones
        if re.match(r"[lr]_(?:idx|mid|rng|thb|pky)_", bone.name)
    }
    if not fingers or fingers & (uniform_used_joint_hashes(body) | uniform_used_joint_hashes(accessory)):
        return None
    stem = f"sk{body_variant[1]}{body_variant[2]}"
    base = body.parent.parent / f"sk{body.parent.name[1:]}" / stem
    for suffix in (".g4pkm", ".g4md"):
        candidate = base.with_suffix(suffix)
        if candidate.is_file() and fingers & uniform_used_joint_hashes(candidate):
            return candidate
    return None


def find_default_ball_model(model_path: Path, prefs: G4ImporterPreferences) -> Path | None:
    for data_root in model_data_roots(model_path, prefs):
        ball_root = data_root / "common" / "chr" / "b000001"
        for extension in (".g4pkm", ".g4md"):
            candidate = ball_root / f"b000001{extension}"
            if candidate.is_file():
                return candidate
    return None


def attach_ball_to_armature(
    path: Path,
    target_armature,
    prefs: G4ImporterPreferences,
    create_report_text: bool,
) -> int:
    ball_bone = next(
        (name for name in ("ball", "c_ball_1_0") if target_armature.pose.bones.get(name) is not None),
        None,
    )
    if ball_bone is None:
        raise RuntimeError(f"Target rig has no ball bone: {target_armature.name}")

    _, imported_names = import_g4_model(path, prefs, create_report_text)
    imported_objects = [bpy.data.objects.get(name) for name in imported_names]
    imported_objects = [obj for obj in imported_objects if obj is not None]
    source_armatures = {obj for obj in imported_objects if obj.type == "ARMATURE"}
    bone_matrix = target_armature.matrix_world @ target_armature.pose.bones[ball_bone].matrix
    attached = 0
    for obj in imported_objects:
        if obj.type != "MESH":
            continue
        world_matrix = obj.matrix_world.copy()
        for modifier in tuple(obj.modifiers):
            if modifier.type == "ARMATURE":
                obj.modifiers.remove(modifier)
        obj.parent = target_armature
        obj.parent_type = "BONE"
        obj.parent_bone = ball_bone
        obj.matrix_parent_inverse = bone_matrix.inverted_safe()
        obj.matrix_world = world_matrix
        obj["g4_ball_source"] = str(path)
        obj["g4_ball_bone"] = ball_bone
        attached += 1
    for source_armature in source_armatures:
        bpy.data.objects.remove(source_armature, do_unlink=True)
    return attached


def import_character_parts_for_armature(
    model_path: Path,
    target_armature,
    prefs: G4ImporterPreferences,
    automatic: bool,
    body_path: str,
    shoes_path: str,
    accessory_path: str,
    gloves_path: str,
    armband_path: str,
    nameplate_path: str,
    create_report_text: bool,
    character_part_stem: str = "",
    preserve_part_armatures: bool = False,
) -> tuple[int, list[Path]]:
    explicit_body = bool(body_path)
    explicit_shoes = bool(shoes_path)
    body = Path(bpy.path.abspath(body_path)) if explicit_body else (
        find_character_part(model_path, "u", prefs, character_part_stem) if automatic else None
    )
    if body is not None and not explicit_body:
        body = declared_body_variant_for_character(body, model_path, prefs)
    shoes = Path(bpy.path.abspath(shoes_path)) if explicit_shoes else (
        find_character_part(model_path, "s", prefs, character_part_stem) if automatic else None
    )
    accessory = Path(bpy.path.abspath(accessory_path)) if accessory_path else None
    if accessory is None and body is not None:
        accessory = find_accessory_part_for_body(body, prefs)
    if body is not None and accessory is not None and not gloves_path:
        if not accessory_path or accessory == find_accessory_part_for_body(body, prefs):
            accessory = find_missing_hands(body, accessory, target_armature) or accessory
    paths = [
        body,
        shoes,
        accessory,
        *(Path(bpy.path.abspath(value)) for value in (gloves_path, armband_path, nameplate_path) if value),
    ]
    selected = []
    for path in paths:
        if path is None:
            continue
        if not path.is_file() or path.suffix.lower() not in MODEL_EXTENSIONS:
            raise RuntimeError(f"Character part not found or unsupported: {path}")
        if path not in selected:
            selected.append(path)
    attached = sum(
        attach_part_to_armature(
            path,
            target_armature,
            prefs,
            create_report_text,
            preserve_part_armatures=preserve_part_armatures,
        )
        for path in selected
    )
    return attached, selected


def saved_character_import_parts(prefs) -> dict:
    try:
        value = json.loads(getattr(prefs, "character_import_parts", "{}") or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def autofill_character_setup_parts(operator) -> None:
    """Set the modular defaults for the head currently selected in the dialog."""
    head_path = Path(bpy.path.abspath(operator.head_model or operator.model_path))
    if not head_path.is_file():
        return
    prefs = addon_preferences()
    skin_color = globals().get("character_skin_color_from_model")
    if skin_color is not None:
        resolved_skin_color = skin_color(head_path, prefs)
        if resolved_skin_color is not None and hasattr(operator, "skin_color"):
            operator.skin_color = resolved_skin_color
    body = find_character_part(head_path, "u", prefs)
    if body is not None:
        body = declared_body_variant_for_character(body, head_path, prefs)
    shoes = find_character_part(head_path, "s", prefs)
    accessory = find_accessory_part_for_body(body, prefs) if body is not None else None
    for key, path in (
        ("body_model", body),
        ("shoes_model", shoes),
        ("accessory_model", accessory),
    ):
        if path is not None:
            setattr(operator, key, str(path))


def character_setup_head_changed(operator, _context) -> None:
    if operator.allow_head_override:
        autofill_character_setup_parts(operator)


def event_setup_actor_model(directory: Path, actor: str, prefs) -> Path | None:
    models = g4_animation_addon.resolve_event_actor_models(directory, prefs)
    manifest_model = models.get(actor, models.get(g4_animation_addon.event_actor_base_id(actor), ""))
    if manifest_model and re.fullmatch(r"[A-Za-z]{1,3}\d{4,10}", manifest_model):
        alias_path = directory / f"{manifest_model}_s00_p00_c0000.g4pk"
        model = g4_animation_addon.resolve_model_path(alias_path, getattr(prefs, "raw_data_root", ""))
        if model is not None:
            return model
    packages = g4_animation_addon.collect_event_packages(directory).get(actor) or []
    if not packages:
        return None
    return g4_animation_addon.resolve_model_path(packages[0], getattr(prefs, "raw_data_root", ""))


class IMPORT_OT_level5_g4_character_setup(Operator):
    """Collect character cosmetics once, after the primary file picker."""

    bl_idname = "import_scene.level5_g4_character_setup"
    bl_label = "Character Parts"
    bl_options = {"REGISTER", "UNDO"}

    model_path: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    animation_path: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    animation_settings_json: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    event_directory: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    event_actors_json: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    event_selected_json: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    event_actor_index: IntProperty(default=0, options={"HIDDEN", "SKIP_SAVE"})
    event_import_effects: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    allow_head_override: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    create_report_text: BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})
    head_model: StringProperty(name="Head", subtype="FILE_PATH", update=character_setup_head_changed)
    body_model: StringProperty(name="Body", subtype="FILE_PATH")
    shoes_model: StringProperty(name="Shoes", subtype="FILE_PATH")
    accessory_model: StringProperty(name="Arms/Neck", subtype="FILE_PATH")
    skin_color: FloatVectorProperty(
        name="Skin Mask",
        subtype="COLOR",
        size=4,
        min=0.0,
        max=1.0,
        default=(1.0, 1.0, 1.0, 1.0),
    )
    gloves_model: StringProperty(name="Gloves", subtype="FILE_PATH")
    armband_model: StringProperty(name="Captain Armband", subtype="FILE_PATH")
    nameplate_model: StringProperty(name="Nameplate", subtype="FILE_PATH")
    attach_ball: BoolProperty(name="Attach Ball")
    ball_model: StringProperty(name="Ball Model", subtype="FILE_PATH")

    def invoke(self, context, event):
        saved = saved_character_import_parts(addon_preferences())
        if self.event_directory:
            prefs = addon_preferences()
            directory = Path(bpy.path.abspath(self.event_directory))
            g4_animation_addon.append_event_file_log(
                f"character setup invoke: event={directory}; actor_index={self.event_actor_index}"
            )
            actors = json.loads(self.event_actors_json or "[]")
            if self.event_actor_index >= len(actors):
                g4_animation_addon.append_event_file_log(
                    f"character setup cancelled: actor index outside list (count={len(actors)})"
                )
                self.report({"ERROR"}, "Event actor selection is out of range")
                return {"CANCELLED"}
            actor = actors[self.event_actor_index]
            g4_animation_addon.append_event_file_log(
                f"character setup dialog requested: actor={actor}; actor_count={len(actors)}"
            )
            try:
                event_saved = json.loads(getattr(prefs, "event_character_parts", "{}") or "{}")
            except json.JSONDecodeError:
                event_saved = {}
            selected = dict(event_saved.get(actor) or {})
            if not selected.get("head"):
                model = event_setup_actor_model(directory, actor, prefs)
                if model is not None:
                    selected["head"] = str(model)
            self.allow_head_override = True
            self.model_path = selected.get("head") or self.model_path
            self.head_model = selected.get("head") or self.model_path
            autofill_character_setup_parts(self)
            defaults = g4_animation_addon.event_part_defaults(directory, actor, prefs)
            overrides = g4_animation_addon.EVENT_PART_OVERRIDES.get(directory.name, {}).get(actor, {})
            for key, value in defaults.items():
                if g4_animation_addon.event_part_needs_default(selected.get(key, ""), key, overrides):
                    selected[key] = value
            self.body_model = selected.get("body") or self.body_model
            self.shoes_model = selected.get("shoes") or self.shoes_model
            self.accessory_model = selected.get("accessory") or self.accessory_model
            self.gloves_model = selected.get("gloves") or self.gloves_model
            self.armband_model = selected.get("armband") or self.armband_model
            self.nameplate_model = selected.get("nameplate") or self.nameplate_model
            self.attach_ball = bool(selected.get("attach_ball", False))
            self.ball_model = selected.get("ball") or self.ball_model
            self.skin_color = g4_animation_addon.event_skin_color_value(
                selected.get("skin_color"),
                g4_animation_addon.event_skin_color_from_head(self.head_model, prefs) or self.skin_color,
            )
            return context.window_manager.invoke_props_dialog(self, width=660)

        selected_model = Path(bpy.path.abspath(self.model_path))
        if self.allow_head_override and not self.head_model:
            self.head_model = str(selected_model)
        # A model-specific body profile is safer than reusing the last global
        # choice.  The remaining cosmetic choices do not have a universal
        # counterpart, so retain their saved values as useful defaults.
        autofill_character_setup_parts(self)
        for key in (
            "gloves_model",
            "armband_model", "nameplate_model", "ball_model",
        ):
            if not getattr(self, key):
                setattr(self, key, str(saved.get(key) or ""))
        self.attach_ball = bool(saved.get("attach_ball", self.attach_ball))
        self.skin_color = g4_animation_addon.event_skin_color_value(
            saved.get("skin_color"), self.skin_color
        )
        return context.window_manager.invoke_props_dialog(self, width=660)

    def draw(self, context):
        layout = self.layout
        if self.event_directory:
            actors = json.loads(self.event_actors_json or "[]")
            actor = actors[self.event_actor_index] if self.event_actor_index < len(actors) else "<unknown>"
            layout.label(text=f"Event actor: {actor}", icon="ARMATURE_DATA")
        else:
            layout.label(text=f"Rig: {Path(self.model_path).name}", icon="ARMATURE_DATA")
        if self.allow_head_override:
            layout.prop(self, "head_model")
        layout.label(text="Body, shoes and arms/neck are prefilled from the selected head.")
        layout.prop(self, "body_model")
        layout.prop(self, "shoes_model")
        layout.prop(self, "accessory_model")
        layout.prop(self, "skin_color")
        layout.prop(self, "gloves_model")
        layout.prop(self, "armband_model")
        layout.prop(self, "nameplate_model")
        layout.prop(self, "attach_ball")
        if self.attach_ball:
            layout.prop(self, "ball_model")

    def execute(self, context):
        model_path = Path(bpy.path.abspath(self.head_model or self.model_path))
        if not model_path.is_file() or model_path.suffix.lower() not in MODEL_EXTENSIONS:
            if self.event_directory:
                g4_animation_addon.append_event_file_log(
                    f"character setup cancelled: invalid model={model_path}"
                )
            self.report({"ERROR"}, f"Character model not found or unsupported: {model_path}")
            return {"CANCELLED"}

        values = {
            key: bpy.path.abspath(getattr(self, key)) if getattr(self, key) else ""
            for key in (
                "body_model", "shoes_model", "accessory_model", "gloves_model",
                "armband_model", "nameplate_model", "ball_model",
            )
        }
        values["attach_ball"] = self.attach_ball

        if self.event_directory:
            prefs = addon_preferences()
            directory = Path(bpy.path.abspath(self.event_directory))
            actors = json.loads(self.event_actors_json or "[]")
            actor = actors[self.event_actor_index]
            import_effects = self.event_import_effects
            g4_animation_addon.append_event_file_log(
                f"character setup accepted: actor={actor}; model={model_path}"
            )
            try:
                selected = json.loads(self.event_selected_json or "{}")
            except json.JSONDecodeError:
                selected = {}
            selected[actor] = {
                "head": str(model_path),
                "body": values["body_model"],
                "shoes": values["shoes_model"],
                "accessory": values["accessory_model"],
                "gloves": values["gloves_model"],
                "armband": values["armband_model"],
                "nameplate": values["nameplate_model"],
                "attach_ball": values["attach_ball"],
                "ball": values["ball_model"],
                "skin_color": list(self.skin_color),
            }
            next_index = self.event_actor_index + 1
            if next_index < len(actors):
                next_model = event_setup_actor_model(directory, actors[next_index], prefs)
                g4_animation_addon.append_event_file_log(
                    f"character setup advancing: next_actor={actors[next_index]}; index={next_index}"
                )
                g4_animation_addon.defer_blender_call(
                    lambda import_effects=import_effects: bpy.ops.import_scene.level5_g4_character_setup(
                        "INVOKE_DEFAULT",
                        model_path=str(next_model) if next_model is not None else "",
                        event_directory=str(directory),
                        event_actors_json=json.dumps(actors),
                        event_selected_json=json.dumps(selected),
                        event_actor_index=next_index,
                        event_import_effects=import_effects,
                    ),
                    label="Open next event character setup",
                )
                return {"FINISHED"}
            prefs.event_character_parts = json.dumps(selected, sort_keys=True)
            try:
                bpy.ops.wm.save_userpref()
            except RuntimeError:
                pass
            g4_animation_addon.append_event_file_log(
                f"character setup complete: starting event import; import_effects={self.event_import_effects}"
            )
            g4_animation_addon.defer_blender_call(
                lambda import_effects=import_effects: bpy.ops.import_scene.level5_g4_event_folder(
                    "EXEC_DEFAULT",
                    directory=str(directory),
                    import_effects=import_effects,
                    prompt_character_parts=False,
                    character_parts_json=json.dumps(selected),
                ),
                label="Start event import after character setup",
            )
            return {"FINISHED"}

        addon_preferences().character_import_parts = json.dumps(
            {**values, "skin_color": list(self.skin_color)}, sort_keys=True
        )
        if self.animation_path:
            settings = json.loads(self.animation_settings_json or "{}")
            settings["prompt_for_models"] = False
            return bpy.ops.import_scene.level5_g4mt(
                "EXEC_DEFAULT",
                filepath=self.animation_path,
                model_path=str(model_path),
                import_model=True,
                import_character_parts=True,
                **values,
                **settings,
            )
        return bpy.ops.import_scene.level5_g4(
            "EXEC_DEFAULT",
            filepath=str(model_path),
            create_report_text=self.create_report_text,
            import_character_parts=True,
            character_setup_complete=True,
            **values,
        )


class IMPORT_OT_level5_g4(Operator, ImportHelper):
    bl_idname = "import_scene.level5_g4"
    bl_label = "Import Level-5 G4 Model"
    bl_options = {"REGISTER", "UNDO"}

    progress_text: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    progress_value: FloatProperty(options={"HIDDEN", "SKIP_SAVE"}, min=0.0, max=1.0)
    progress_window_open: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    filename_ext = ".g4md"
    filter_glob: StringProperty(
        default="*.g4md;*.g4pkm",
        options={"HIDDEN"},
    )
    files: CollectionProperty(
        type=OperatorFileListElement,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    directory: StringProperty(
        subtype="DIR_PATH",
        options={"HIDDEN", "SKIP_SAVE"},
    )
    create_report_text: BoolProperty(
        name="Create Report Text",
        default=True,
        description="Create a Blender text block with the exporter summary",
    )
    import_character_parts: BoolProperty(
        name="Import Character Parts",
        default=True,
        description="Attach selected uniform, shoes and optional character accessories to the character rig",
    )
    auto_character_parts: BoolProperty(
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    character_setup_complete: BoolProperty(
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    skip_character_setup: BoolProperty(
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    event_effects: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    force_character_styling: BoolProperty(
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    body_model: StringProperty(
        name="Body Model",
        description="Optional u*.g4md/.g4pkm override; empty detects the matching body automatically",
    )
    shoes_model: StringProperty(
        name="Shoes Model",
        description="Optional s*.g4md/.g4pkm override; empty detects matching shoes automatically",
    )
    accessory_model: StringProperty(
        name="Arms / Neck",
        description="Optional sk*.g4md/.g4pkm part; matching sk* is attached automatically for a selected u* body",
    )
    gloves_model: StringProperty(name="Gloves Model", description="Optional g*.g4md/.g4pkm gloves part")
    armband_model: StringProperty(name="Captain Armband Model", description="Optional m*.g4md/.g4pkm armband part")
    nameplate_model: StringProperty(name="Nameplate Model", description="Optional n*.g4md/.g4pkm nameplate part")
    attach_ball: BoolProperty(name="Attach Ball", default=False)
    ball_model: StringProperty(name="Ball Model", description="Optional b000001.g4pkm override")
    character_part_stem: StringProperty(
        options={"HIDDEN", "SKIP_SAVE"},
    )
    preserve_character_part_armatures: BoolProperty(
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    def invoke(self, context, event):
        self.auto_character_parts = False
        self.character_setup_complete = False
        return ImportHelper.invoke(self, context, event)

    def draw(self, context):
        if self.progress_window_open:
            self.layout.label(text=self.progress_text, icon="FILE_REFRESH")
            self.layout.progress(factor=self.progress_value, type="BAR", text="Model import")
            return
        layout = self.layout
        layout.prop(self, "create_report_text")

    def execute(self, context):
        base_path = Path(self.filepath)
        if self.files:
            directory = Path(getattr(self, "directory", "") or base_path.parent)
            paths = [directory / item.name for item in self.files if Path(item.name).suffix.lower() in MODEL_EXTENSIONS]
        else:
            paths = [base_path]

        append_import_log(
            f"model batch execute: paths={len(paths)}; character_parts={self.import_character_parts}; "
            f"setup_complete={self.character_setup_complete}; skip_setup={self.skip_character_setup}; "
            f"models={[str(path) for path in paths]}"
        )

        unsupported = [path for path in paths if path.suffix.lower() not in MODEL_EXTENSIONS]
        if unsupported:
            append_import_log(f"model batch cancelled: unsupported={unsupported}")
            suffixes = ", ".join(sorted({path.suffix or "<none>" for path in unsupported}))
            self.report({"ERROR"}, f"Unsupported G4 model extension: {suffixes}")
            return {"CANCELLED"}
        if not paths:
            append_import_log("model batch cancelled: no supported paths")
            self.report({"ERROR"}, "No supported G4 model files selected")
            return {"CANCELLED"}

        if (
            not self.character_setup_complete
            and not self.skip_character_setup
            and len(paths) == 1
            and re.fullmatch(r"c\d{6,8}", paths[0].stem, re.IGNORECASE)
        ):
            selected_path = str(paths[0])
            create_report_text = self.create_report_text
            append_import_log(
                f"model batch opening character setup: model={selected_path}"
            )
            defer_import_call(
                lambda: bpy.ops.import_scene.level5_g4_character_setup(
                    "INVOKE_DEFAULT",
                    model_path=selected_path,
                    create_report_text=create_report_text,
                ),
                label="Open character setup from model batch",
            )
            return {"FINISHED"}

        append_import_log("model batch continuing directly to model imports")

        prefs = addon_preferences()
        selected_rig = context.active_object
        if selected_rig is None or selected_rig.type != "ARMATURE":
            selected_rig = None
        return start_import_progress(
            self,
            context,
            len(paths),
            "Preparing G4 model import…",
            self._import_models(context, paths, prefs, selected_rig),
        )

    def modal(self, context, event):
        return modal_import_progress(self, context, event)

    def _import_models(self, context, paths, prefs, selected_rig):
        imported_total = 0
        part_mesh_total = 0
        imported_parts = []
        summaries = []
        total_paths = len(paths)
        try:
            undo_scope = suspended_global_undo(context) if total_paths > 1 else nullcontext()
            with undo_scope:
                for index, path in enumerate(paths, start=1):
                    yield index - 1, total_paths, f"Importing model {index}/{total_paths}: {path.name}"
                    append_import_log(f"model batch importing {index}/{total_paths}: {path}")
                    target_armature = selected_rig if is_modular_character_part(path) else None
                    if target_armature is not None:
                        append_import_trace("import.selected_rig", path=path, target=target_armature.name)
                    summary, imported_names = import_g4_model(
                        path,
                        prefs,
                        self.create_report_text,
                        target_armature=target_armature,
                        apply_styling=True if self.force_character_styling else None,
                        event_effects=self.event_effects,
                    )
                    summaries.append(summary)
                    imported_total += len(imported_names)
                    armatures = imported_armatures(imported_names)
                    if self.import_character_parts and armatures and re.fullmatch(r"c\d{6,8}", path.stem, re.IGNORECASE):
                        attached, part_paths = import_character_parts_for_armature(
                            path,
                            armatures[0],
                            prefs,
                            self.auto_character_parts,
                            self.body_model,
                            self.shoes_model,
                            self.accessory_model,
                            self.gloves_model,
                            self.armband_model,
                            self.nameplate_model,
                            self.create_report_text,
                            self.character_part_stem,
                            self.preserve_character_part_armatures,
                        )
                        part_mesh_total += attached
                        imported_parts.extend(part_paths)
                        if self.attach_ball:
                            ball_path = Path(bpy.path.abspath(self.ball_model)) if self.ball_model else find_default_ball_model(path, prefs)
                            if ball_path is None:
                                raise RuntimeError("Default ball model b000001 was not found")
                            part_mesh_total += attach_ball_to_armature(ball_path, armatures[0], prefs, self.create_report_text)
                    yield index, total_paths, f"Imported model {index}/{total_paths}: {path.name}"
        except Exception as exc:
            append_import_log(f"model batch failed: {exc}\n{traceback.format_exc()}")
            raise

        summary = summaries[-1]
        materials = summary.get("material_textures", {})
        hashes = summary.get("texture_hashes", {})
        missing = materials.get("missing") or []
        if len(summaries) == 1:
            message = (
                f"Imported {Path(summary['resolved_model']).name}: "
                f"{imported_total} objects, "
                f"materials {materials.get('resolved', 0)}/{materials.get('total', 0)}, "
                f"hashes {hashes.get('resolved', 0)}/{hashes.get('total', 0)}"
            )
        else:
            message = f"Imported {len(summaries)} G4 models: {imported_total} objects"
        if missing:
            message += f"; missing: {', '.join(missing[:4])}"
        if imported_parts:
            message += f"; parts {len(imported_parts)} ({part_mesh_total} meshes)"
        append_import_log(f"model batch complete: models={len(summaries)}; objects={imported_total}")
        return message



def collect_model_paths(directory: Path, recursive: bool) -> list[Path]:
    iterator = directory.rglob("*") if recursive else directory.iterdir()
    candidates = sorted(
        path
        for path in iterator
        if path.is_file() and path.suffix.lower() in MODEL_EXTENSIONS
    )
    by_folder_stem: dict[tuple[Path, str], Path] = {}
    for path in candidates:
        key = (path.parent, path.stem)
        previous = by_folder_stem.get(key)
        if previous is None or (previous.suffix.lower() == ".g4md" and path.suffix.lower() == ".g4pkm"):
            by_folder_stem[key] = path
    return sorted(by_folder_stem.values(), key=lambda item: item.as_posix())


def collect_model_paths_auto(directory: Path, recursive: bool) -> list[Path]:
    paths = collect_model_paths(directory, recursive)
    if paths or recursive:
        return paths
    return collect_model_paths(directory, True)


def collect_model_paths_progress(directory: Path, recursive: bool):
    paths = []
    folders_scanned = 0

    def scan(include_subfolders):
        nonlocal folders_scanned
        found = []
        for current, directories, filenames in os.walk(directory):
            if not include_subfolders:
                directories[:] = []
            folders_scanned += 1
            found.extend(
                Path(current) / filename
                for filename in filenames
                if Path(filename).suffix.lower() in MODEL_EXTENSIONS
            )
            yield 0, 1, f"Scanning folder {folders_scanned}: {Path(current).name or directory.name}"
        return found

    paths = yield from scan(recursive)
    if not paths and not recursive:
        paths = yield from scan(True)

    by_folder_stem: dict[tuple[Path, str], Path] = {}
    for path in paths:
        key = (path.parent, path.stem)
        previous = by_folder_stem.get(key)
        if previous is None or (previous.suffix.lower() == ".g4md" and path.suffix.lower() == ".g4pkm"):
            by_folder_stem[key] = path
    return sorted(by_folder_stem.values(), key=lambda item: item.as_posix())


def preferred_model_path(previous: Path | None, candidate: Path) -> Path:
    if previous is None:
        return candidate
    previous_suffix = previous.suffix.lower()
    candidate_suffix = candidate.suffix.lower()
    if previous_suffix == ".g4md" and candidate_suffix == ".g4pkm":
        return candidate
    if previous_suffix == candidate_suffix and len(candidate.parts) < len(previous.parts):
        return candidate
    return previous


def map_root_from_directory(directory: Path) -> Path | None:
    for candidate in (directory, *directory.parents):
        if candidate.name.lower() == "map":
            return candidate
    return None


def collect_map_model_path_index(map_root: Path) -> dict[str, Path]:
    by_stem: dict[str, Path] = {}
    for path in map_root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in MODEL_EXTENSIONS:
            continue
        stem = path.stem.lower()
        by_stem[stem] = preferred_model_path(by_stem.get(stem), path)
    return by_stem


def append_referenced_map_paths(directory: Path, paths: list[Path]) -> tuple[list[Path], dict[str, list[dict]], list[Path]]:
    map_root = map_root_from_directory(directory)
    if map_root is None:
        stems = {path.stem.lower() for path in paths}
        return paths, map_scene_placements(directory, stems), []

    path_index = collect_map_model_path_index(map_root)
    all_stems = set(path_index)
    placements_by_asset = map_scene_placements(directory, all_stems)
    selected_stems = {path.stem.lower() for path in paths}
    selected_paths = {path.resolve() for path in paths}
    referenced_paths = []
    for stem in sorted(placements_by_asset):
        if stem in selected_stems:
            continue
        path = path_index.get(stem)
        if path is None or path.resolve() in selected_paths:
            continue
        referenced_paths.append(path)
        selected_stems.add(stem)
        selected_paths.add(path.resolve())
    if not referenced_paths:
        return paths, placements_by_asset, []
    return paths + referenced_paths, placements_by_asset, referenced_paths


def is_character_model(path: Path) -> bool:
    parents = {part.lower() for part in path.parent.parts}
    if "map" in parents:
        return False
    return "chr" in parents or path.stem.lower().startswith("ei")


def auto_hide_map_parts(imported_names: set[str]) -> int:
    hidden = 0
    for object_name in imported_names:
        obj = bpy.data.objects.get(object_name)
        if obj is None:
            continue
        lowered = obj.name.lower()
        auxiliary = any(token in lowered for token in ("sdw", "shadow", "culling"))
        if not auxiliary and re.search(r"(?:^|_)lv[12](?:_|$)", lowered):
            auxiliary = any(token in lowered for token in ("lod", "range", "model_sdw", "shadow", "culling", "sdw"))
        if not auxiliary:
            continue
        obj.hide_viewport = True
        obj.hide_render = True
        obj.hide_set(True)
        obj["g4_map_auto_hidden"] = True
        hidden += 1
    return hidden


def placement_matrix(values: list[float]) -> Matrix:
    native = Matrix(tuple(tuple(values[row * 4 : row * 4 + 4]) for row in range(4)))
    conversion = blender_from_g4_matrix()
    return conversion @ native @ conversion.inverted()


def duplicate_imported_objects(objects: list[bpy.types.Object]) -> list[bpy.types.Object]:
    copies = {source: source.copy() for source in objects}
    for source, duplicate in copies.items():
        for collection in source.users_collection:
            collection.objects.link(duplicate)
        if source.parent in copies:
            duplicate.parent = copies[source.parent]
        for modifier in duplicate.modifiers:
            if hasattr(modifier, "object") and modifier.object in copies:
                modifier.object = copies[modifier.object]
        for constraint in duplicate.constraints:
            if hasattr(constraint, "target") and constraint.target in copies:
                constraint.target = copies[constraint.target]
    return list(copies.values())


def apply_map_placements(
    source_path: Path,
    imported_names: set[str],
    placements: list[dict],
) -> int:
    if not placements:
        return 0
    source_objects = [bpy.data.objects.get(name) for name in imported_names]
    source_objects = [obj for obj in source_objects if obj is not None]
    instances = [source_objects] + [duplicate_imported_objects(source_objects) for _ in placements[1:]]
    placed = 0
    for placement, objects in zip(placements, instances):
        object_set = set(objects)
        matrix = placement_matrix(placement["matrix"])
        for obj in objects:
            if obj.parent not in object_set:
                obj.matrix_world = matrix @ obj.matrix_world
            obj["g4_map_asset"] = source_path.stem
            obj["g4_map_node"] = placement["node_name"]
            obj["g4_map_node_index"] = placement["node_index"]
        placed += 1
    return placed


class IMPORT_OT_level5_g4_folder(Operator):
    bl_idname = "import_scene.level5_g4_folder"
    bl_label = "Import Level-5 G4 Model Folder"
    bl_options = {"REGISTER"}

    progress_text: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    progress_value: FloatProperty(options={"HIDDEN", "SKIP_SAVE"}, min=0.0, max=1.0)
    progress_window_open: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    directory: StringProperty(
        name="Folder",
        subtype="DIR_PATH",
        options={"SKIP_SAVE"},
    )
    recursive: BoolProperty(
        name="Recursive",
        default=True,
        description="Import models from subfolders too",
    )
    create_report_text: BoolProperty(
        name="Create Report Text",
        default=True,
        description="Create Blender text blocks with exporter summaries",
    )
    import_character_parts: BoolProperty(
        name="Import Character Parts",
        default=False,
    )
    auto_character_parts: BoolProperty(
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    body_model: StringProperty(name="Body Model")
    shoes_model: StringProperty(name="Shoes Model")
    accessory_model: StringProperty(name="Arms / Neck")
    gloves_model: StringProperty(name="Gloves Model")
    armband_model: StringProperty(name="Captain Armband Model")
    nameplate_model: StringProperty(name="Nameplate Model")
    attach_ball: BoolProperty(name="Attach Ball", default=False)
    ball_model: StringProperty(name="Ball Model")
    preserve_character_part_armatures: BoolProperty(
        default=False,
        options={"HIDDEN", "SKIP_SAVE"},
    )

    def invoke(self, context, event):
        self.auto_character_parts = False
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        if self.progress_window_open:
            self.layout.label(text=self.progress_text, icon="FILE_REFRESH")
            self.layout.progress(factor=self.progress_value, type="BAR", text="Folder import")
            return
        layout = self.layout
        layout.prop(self, "recursive")
        layout.prop(self, "create_report_text")
        layout.prop(self, "import_character_parts")
        if self.import_character_parts:
            layout.prop(self, "body_model")
            layout.prop(self, "shoes_model")
            layout.prop(self, "accessory_model")
            layout.prop(self, "gloves_model")
            layout.prop(self, "armband_model")
            layout.prop(self, "nameplate_model")
            layout.prop(self, "attach_ball")
            if self.attach_ball:
                layout.prop(self, "ball_model")

    def execute(self, context):
        directory = Path(bpy.path.abspath(self.directory or ""))
        append_import_log(
            f"model folder batch execute: directory={directory}; recursive={self.recursive}; "
            f"character_parts={self.import_character_parts}"
        )
        if not directory.exists() or not directory.is_dir():
            append_import_log("model folder batch cancelled: directory does not exist")
            self.report({"ERROR"}, f"Folder not found: {directory}")
            return {"CANCELLED"}

        prefs = addon_preferences()
        return start_import_progress(
            self,
            context,
            1,
            "Scanning model folder…",
            self._import_folder(context, directory, prefs),
        )

    def modal(self, context, event):
        return modal_import_progress(self, context, event)

    def _import_folder(self, context, directory, prefs):
        paths = yield from collect_model_paths_progress(directory, self.recursive)
        if not paths:
            append_import_log("model folder batch cancelled: no models found")
            raise RuntimeError(f"No .g4md/.g4pkm models found in {directory}")

        paths, placements_by_asset, referenced_paths = append_referenced_map_paths(directory, paths)
        total_paths = len(paths)
        imported_total = 0
        placed_total = 0
        hidden_total = 0
        yield 0, total_paths, "Preparing G4 folder import…"
        append_import_log(
            f"model folder batch prepared: models={total_paths}; referenced={len(referenced_paths)}"
        )
        try:
            with suspended_global_undo(context):
                for index, path in enumerate(paths, start=1):
                    yield index - 1, total_paths, f"Importing model {index}/{total_paths}: {path.name}"
                    character_model = is_character_model(path)
                    append_import_log(
                        f"model folder batch importing {index}/{total_paths}: {path}; character={character_model}"
                    )
                    _, imported_names = import_g4_model(
                        path,
                        prefs,
                        self.create_report_text,
                        apply_styling=character_model,
                    )
                    imported_total += len(imported_names)
                    if not character_model:
                        hidden_total += auto_hide_map_parts(imported_names)
                    placed_total += apply_map_placements(
                        path,
                        imported_names,
                        placements_by_asset.get(path.stem.lower(), []),
                    )
                    armatures = imported_armatures(imported_names)
                    if self.import_character_parts and armatures and re.fullmatch(r"c\d{6,8}", path.stem, re.IGNORECASE):
                        attached, _ = import_character_parts_for_armature(
                            path,
                            armatures[0],
                            prefs,
                            False,
                            self.body_model,
                            self.shoes_model,
                            self.accessory_model,
                            self.gloves_model,
                            self.armband_model,
                            self.nameplate_model,
                            self.create_report_text,
                            preserve_part_armatures=self.preserve_character_part_armatures,
                        )
                        imported_total += attached
                        if self.attach_ball:
                            ball_path = Path(bpy.path.abspath(self.ball_model)) if self.ball_model else find_default_ball_model(path, prefs)
                            if ball_path is None:
                                raise RuntimeError("Default ball model b000001 was not found")
                            imported_total += attach_ball_to_armature(ball_path, armatures[0], prefs, self.create_report_text)
                    yield index, total_paths, f"Imported model {index}/{total_paths}: {path.name}"
        except Exception as exc:
            append_import_log(f"model folder batch failed: {exc}\n{traceback.format_exc()}")
            raise

        message = f"Imported {len(paths)} G4 models from folder: {imported_total} objects"
        if referenced_paths:
            message += f"; included {len(referenced_paths)} referenced map assets"
        if placements_by_asset:
            message += f"; reconstructed {placed_total} map placements"
        if hidden_total:
            message += f"; hidden {hidden_total} auxiliary map objects"
        append_import_log(
            f"model folder batch complete: models={len(paths)}; referenced={len(referenced_paths)}; objects={imported_total}"
        )
        return message



class IMPORT_OT_level5_g4_character_parts(Operator):
    bl_idname = "import_scene.level5_g4_character_parts"
    bl_label = "Attach Level-5 G4 Character Parts"
    bl_options = {"REGISTER", "UNDO"}

    body_model: StringProperty(name="Body Model", subtype="FILE_PATH")
    shoes_model: StringProperty(name="Shoes Model", subtype="FILE_PATH")
    accessory_model: StringProperty(name="Arms / Neck", subtype="FILE_PATH")
    gloves_model: StringProperty(name="Gloves Model", subtype="FILE_PATH")
    armband_model: StringProperty(name="Captain Armband Model", subtype="FILE_PATH")
    nameplate_model: StringProperty(name="Nameplate Model", subtype="FILE_PATH")
    attach_ball: BoolProperty(name="Attach Ball", default=False)
    ball_model: StringProperty(name="Ball Model", subtype="FILE_PATH")

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == "ARMATURE"

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=620)

    def draw(self, context):
        layout = self.layout
        layout.label(text=f"Target rig: {context.active_object.name}")
        layout.prop(self, "body_model")
        layout.prop(self, "shoes_model")
        layout.prop(self, "accessory_model")
        layout.prop(self, "gloves_model")
        layout.prop(self, "armband_model")
        layout.prop(self, "nameplate_model")
        layout.prop(self, "attach_ball")
        if self.attach_ball:
            layout.prop(self, "ball_model")

    def execute(self, context):
        target = context.active_object
        prefs = addon_preferences()
        body_model = Path(bpy.path.abspath(self.body_model)) if self.body_model else None
        paths = [
            path
            for path in (
                body_model,
                *(Path(bpy.path.abspath(value)) for value in (
                    self.shoes_model, self.accessory_model,
                    self.gloves_model, self.armband_model, self.nameplate_model,
                ) if value),
            )
            if path is not None
        ]
        if not paths and not self.attach_ball:
            self.report({"WARNING"}, "No character part selected")
            return {"CANCELLED"}
        invalid = [path for path in paths if not path.is_file() or path.suffix.lower() not in MODEL_EXTENSIONS]
        if invalid:
            self.report({"ERROR"}, f"Character part not found or unsupported: {invalid[0]}")
            return {"CANCELLED"}
        try:
            attached = sum(attach_part_to_armature(path, target, prefs, False) for path in paths)
            if self.attach_ball:
                ball_path = Path(bpy.path.abspath(self.ball_model)) if self.ball_model else find_default_ball_model(Path(), prefs)
                if ball_path is None:
                    raise RuntimeError("Default ball model b000001 was not found")
                attached += attach_ball_to_armature(ball_path, target, prefs, False)
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Attached {len(paths)} character parts: {attached} meshes")
        return {"FINISHED"}


def level5_character_parameter_modifier(obj):
    if obj is None or obj.type != "MESH":
        return None
    modifier = obj.modifiers.get("Level-5 Character Parameters")
    return modifier if modifier is not None and modifier.type == "NODES" else None


class OBJECT_OT_level5_mask_recolor(bpy.types.Operator):
    bl_idname = "object.level5_mask_recolor"
    bl_label = "Mask Recolor"
    bl_description = "Choose the colors applied to the red, green and blue mask channels"
    bl_options = {"REGISTER", "UNDO"}

    red_color: FloatVectorProperty(name="Red Mask", subtype="COLOR", size=4, min=0.0, max=1.0, default=(1.0, 1.0, 1.0, 1.0))
    green_color: FloatVectorProperty(name="Green Mask", subtype="COLOR", size=4, min=0.0, max=1.0, default=(1.0, 1.0, 1.0, 1.0))
    blue_color: FloatVectorProperty(name="Blue Mask", subtype="COLOR", size=4, min=0.0, max=1.0, default=(1.0, 1.0, 1.0, 1.0))

    @staticmethod
    def socket(modifier, label):
        group = modifier.node_group
        if group is None:
            return None
        return next(
            (
                item
                for item in group.interface.items_tree
                if getattr(item, "in_out", None) == "INPUT" and item.name == label
            ),
            None,
        )

    @staticmethod
    def color_property(attribute_name):
        return f"{attribute_name.removeprefix('g4_mask_').removesuffix('_color')}_color"

    def invoke(self, context, event):
        modifier = level5_character_parameter_modifier(context.object)
        if modifier is None:
            self.report({"ERROR"}, "Select a mesh with Level-5 Character Parameters")
            return {"CANCELLED"}
        for label, attribute_name, _ in CHARACTER_MASK_COLOR_SOCKETS:
            socket = self.socket(modifier, label)
            if socket is not None:
                setattr(
                    self,
                    self.color_property(attribute_name),
                    modifier_input_value(modifier, socket.identifier, (1.0, 1.0, 1.0, 1.0)),
                )
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        layout.label(text="Recolor mask channels", icon="COLOR")
        layout.prop(self, "red_color")
        layout.prop(self, "green_color")
        layout.prop(self, "blue_color")

    def execute(self, context):
        modifier = level5_character_parameter_modifier(context.object)
        if modifier is None:
            self.report({"ERROR"}, "Select a mesh with Level-5 Character Parameters")
            return {"CANCELLED"}
        for label, attribute_name, _ in CHARACTER_MASK_COLOR_SOCKETS:
            socket = self.socket(modifier, label)
            if socket is not None:
                set_modifier_input_value(modifier, socket.identifier, getattr(self, self.color_property(attribute_name)))
        return {"FINISHED"}


class OBJECT_PT_level5_mask_recolor(bpy.types.Panel):
    bl_label = "Level-5 Mask Recolor"
    bl_idname = "OBJECT_PT_level5_mask_recolor"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "modifier"

    @classmethod
    def poll(cls, context):
        return level5_character_parameter_modifier(context.object) is not None

    def draw(self, context):
        self.layout.operator(OBJECT_OT_level5_mask_recolor.bl_idname, icon="COLOR")


def character_shader_materials_for_object(obj):
    if obj is None or obj.type != "MESH":
        return []
    materials = []
    seen = set()
    for slot in obj.material_slots:
        material = slot.material
        if not material_uses_character_shader(material) or material.name in seen:
            continue
        seen.add(material.name)
        materials.append(material)
    return materials


def set_character_texture_node_image(material, node_name: str, role: str, path: Path) -> bool:
    if material.node_tree is None:
        return False
    node = material.node_tree.nodes.get(node_name)
    if node is None or node.type != "TEX_IMAGE":
        return False
    image = load_image(path)
    if image is None:
        return False
    if role != "base":
        image.colorspace_settings.name = "Non-Color"
    node.image = image
    node.label = path.name
    if role == "base":
        material["g4_base_texture"] = str(path)
    elif role == "mask":
        material["g4_recolor_mask"] = str(path)
    elif role == "normal":
        material["g4_normal_texture"] = str(path)
        material["g4_normal_encoding"] = character_normal_encoding(path)
        normal_texture = node
        normal_channels = material.node_tree.nodes.get("G4 DXT5nm Channels")
        normal_x = material.node_tree.nodes.get("G4 Normal X")
        packed_normal = material.node_tree.nodes.get("G4 Reconstructed Normal")
        normal_xy = material.node_tree.nodes.get("G4 Normal XY")
        if normal_channels is not None and packed_normal is not None and (normal_xy is not None or normal_x is not None):
            links = material.node_tree.links
            source = (
                normal_channels.outputs["Red"]
                if character_normal_encoding(path) == "rgb_nml"
                else normal_texture.outputs["Alpha"]
            )
            targets = (normal_xy.inputs["X"] if normal_xy is not None else normal_x.inputs[0],
                       packed_normal.inputs["Red"])
            for socket in targets:
                links.new(source, socket)
    elif role == "line":
        material["g4_line_texture"] = str(path)
        material["g4_line_informative"] = max(image.size) > 8
    return True


def assign_character_material_textures(material, texture_paths: list[Path]) -> int:
    if not material_uses_character_shader(material) or material.node_tree is None:
        return 0
    base_text = str(material.get("g4_base_texture", "") or "")
    base_path = Path(base_text) if base_text else None
    variants = material_variants_from_index(material.name, base_path, build_texture_index(texture_paths))
    assigned = 0
    for _label, node_name, role in CHARACTER_TEXTURE_NODE_SLOTS:
        path = variants.get(role)
        if path is None and role == "alpha_red":
            path = variants.get("transparent_base")
        if path is None:
            continue
        if set_character_texture_node_image(material, node_name, role, Path(path)):
            assigned += 1
    return assigned


def extract_character_textures_from_g4tx(g4tx_path: Path, output_root: Path | None = None) -> list[Path]:
    path = Path(g4tx_path)
    if output_root is None:
        prefs = addon_preferences()
        output_root = Path(bpy.path.abspath(getattr(prefs, "export_dir", "") or default_export_dir()))
    written = extract_g4tx(path, output_root / "modifier_g4tx" / path.stem)
    for texture_path in written:
        image = load_image(texture_path)
        if image is not None and texture_role(texture_path) != "base":
            image.colorspace_settings.name = "Non-Color"
    return written


def assign_character_textures_from_g4tx(obj, g4tx_path: Path, output_root: Path | None = None) -> int:
    if obj is None or obj.type != "MESH":
        return 0
    written = extract_character_textures_from_g4tx(g4tx_path, output_root)
    assigned = 0
    for material in character_shader_materials_for_object(obj):
        assigned += assign_character_material_textures(material, written)
    return assigned


class OBJECT_OT_level5_load_character_g4tx(bpy.types.Operator, ImportHelper):
    bl_idname = "object.level5_load_character_g4tx"
    bl_label = "Load Character G4TX"
    bl_description = "Extract a G4TX into Blender images; matching Character shader slots are assigned when possible"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".g4tx"
    filter_glob: StringProperty(default="*.g4tx", options={"HIDDEN"})

    def execute(self, context):
        modifier = level5_character_parameter_modifier(context.object)
        if modifier is None:
            self.report({"ERROR"}, "Select a mesh with Level-5 Character Parameters")
            return {"CANCELLED"}
        path = Path(bpy.path.abspath(self.filepath))
        if not path.is_file() or path.suffix.lower() != ".g4tx":
            self.report({"ERROR"}, f"G4TX not found: {path}")
            return {"CANCELLED"}
        try:
            written = extract_character_textures_from_g4tx(path)
            assigned = 0
            for material in character_shader_materials_for_object(context.object):
                assigned += assign_character_material_textures(material, written)
        except Exception as exc:
            self.report({"ERROR"}, f"Failed to load G4TX: {exc}")
            return {"CANCELLED"}
        if assigned <= 0:
            self.report({"INFO"}, f"Loaded {len(written)} textures from {path.name}; assign them manually")
            return {"FINISHED"}
        self.report({"INFO"}, f"Assigned {assigned} Character texture slots from {path.name}")
        return {"FINISHED"}


class OBJECT_PT_level5_character_textures(bpy.types.Panel):
    bl_label = "Level-5 Character Textures"
    bl_idname = "OBJECT_PT_level5_character_textures"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "modifier"

    @classmethod
    def poll(cls, context):
        return level5_character_parameter_modifier(context.object) is not None

    def draw(self, context):
        layout = self.layout
        materials = character_shader_materials_for_object(context.object)
        layout.operator(OBJECT_OT_level5_load_character_g4tx.bl_idname, icon="FILE_FOLDER")
        if not materials:
            layout.label(text="No Character shader material on this mesh", icon="INFO")
            return

        for material in materials:
            box = layout.box()
            box.label(text=material.name, icon="MATERIAL")
            nodes = material.node_tree.nodes if material.node_tree is not None else ()
            shown = 0
            for label, node_name, _role in CHARACTER_TEXTURE_NODE_SLOTS:
                node = nodes.get(node_name) if nodes else None
                if node is None or node.type != "TEX_IMAGE":
                    continue
                row = box.row(align=True)
                row.label(text=label)
                row.template_ID(node, "image", open="image.open")
                shown += 1
            if shown == 0:
                box.label(text="No editable texture nodes found", icon="INFO")


class MATERIAL_PT_level5_character(bpy.types.Panel):
    bl_label = "Level-5 Character"
    bl_idname = "MATERIAL_PT_level5_character"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "material"

    @classmethod
    def poll(cls, context):
        material = context.material
        return material is not None and bool(material.get("g4_level5_toon")) and material.node_tree is not None

    def draw(self, context):
        layout = self.layout
        nodes = context.material.node_tree.nodes

        color = nodes.get("G4 Saturation")
        if color is not None:
            box = layout.box()
            box.label(text="Base Color", icon="COLOR")
            box.prop(color.inputs["Saturation"], "default_value", text="Saturation")
            box.prop(color.inputs["Value"], "default_value", text="Brightness")

        box = layout.box()
        box.label(text="Toon Lighting", icon="LIGHT_SUN")
        direction = nodes.get("G4 Light Direction")
        if direction is not None:
            box.prop(direction.inputs[0], "default_value", text="Light Direction")
        self_shadow = nodes.get("G4 Self Shadow")
        if self_shadow is not None:
            box.prop(self_shadow.outputs[0], "default_value", text="Self Shadow")
        ambient = nodes.get("G4 Toon Ambient")
        if ambient is not None:
            box.prop(ambient.inputs[1], "default_value", text="Light Floor")
            box.prop(ambient.inputs[2], "default_value", text="Shadow Floor")
        dual_toon = nodes.get("G4 Dual Toon Ramp")
        if dual_toon is not None and not dual_toon.inputs[0].is_linked:
            box.prop(dual_toon.inputs[0], "default_value", text="Secondary Shadow")
        shadow_primary = nodes.get("G4 Shadow Color 0")
        if shadow_primary is not None:
            if shadow_primary.type == "RGB":
                box.prop(shadow_primary.outputs[0], "default_value", text="Shadow Color 0")
                box.prop(nodes["G4 Shadow Threshold 0"].outputs[0], "default_value", text="Shadow Band 0")
            else:
                box.prop(shadow_primary.color_ramp.elements[1], "position", text="Shadow Band 0")
        shadow_secondary = nodes.get("G4 Shadow Color 1")
        if shadow_secondary is not None:
            if shadow_secondary.type == "RGB":
                box.prop(shadow_secondary.outputs[0], "default_value", text="Shadow Color 1")
                box.prop(nodes["G4 Shadow Threshold 1"].outputs[0], "default_value", text="Shadow Band 1")
            else:
                box.prop(shadow_secondary.color_ramp.elements[1], "position", text="Shadow Band 1")
        highlight = nodes.get("G4 Highlight")
        if highlight is not None:
            box.prop(highlight.inputs[2], "default_value", text="Highlight Color")
        underlight = nodes.get("G4 Under Light")
        if underlight is not None:
            box.prop(underlight.inputs[2], "default_value", text="Under-light Color")

        box = layout.box()
        box.label(text="Surface", icon="MATERIAL")
        normal = nodes.get("G4 Surface Normal")
        if normal is not None:
            box.prop(normal.inputs["Strength"], "default_value", text="Normal Strength")
        specular = nodes.get("G4 Specular Strength")
        if specular is not None:
            box.prop(specular.inputs[0], "default_value", text="Specular Strength")
        wetness = nodes.get("G4 Wetness")
        if wetness is not None:
            box.prop(wetness.outputs[0], "default_value", text="Wetness")

        outline = nodes.get("G4 UV Outline Width")
        if outline is not None:
            box = layout.box()
            box.label(text="Painted Line Detail", icon="MOD_LINEART")
            box.prop(outline.inputs[1], "default_value", text="Width Threshold")


class G4_MT_import_models(Menu):
    bl_label = 'Models'
    def draw(self, context):
        self.layout.operator(IMPORT_OT_level5_g4.bl_idname, text='G4MD / G4PKM file')
        self.layout.operator(IMPORT_OT_level5_g4_folder.bl_idname, text='Model folder')


class G4_MT_import_animations(Menu):
    bl_label = 'Animations'
    def draw(self, context):
        self.layout.operator(g4_animation_addon.IMPORT_OT_level5_g4mt.bl_idname, text='G4MT/G4PK (Motion) file')
        self.layout.operator(g4_animation_addon.IMPORT_OT_level5_g4cm.bl_idname, text='G4CM (Camera) file')
        self.layout.operator(g4_animation_addon.IMPORT_OT_level5_g4_event_folder.bl_idname, text='Event folder')


class G4_MT_import_files(Menu):
    bl_label = 'LEVEL5 files'
    def draw(self, context):
        self.layout.menu(G4_MT_import_models.__name__)
        self.layout.menu(G4_MT_import_animations.__name__)


class G4_MT_export_models(Menu):
    bl_label = 'Models'
    def draw(self, context):
        self.layout.operator('export_scene.level5_g4_model', text='G4MD file').model_format = 'g4md'
        self.layout.operator('export_scene.level5_g4_model', text='G4PKM file').model_format = 'g4pkm'


class G4_MT_export_animations(Menu):
    bl_label = 'Animations'
    def draw(self, context):
        self.layout.operator('export_scene.level5_g4pk', text='G4PK file')


class G4_MT_export_files(Menu):
    bl_label = 'LEVEL5 files'
    def draw(self, context):
        self.layout.menu(G4_MT_export_models.__name__)
        self.layout.menu(G4_MT_export_animations.__name__)


def menu_func_import(self, context):
    self.layout.menu(G4_MT_import_files.__name__)


classes = [
    G4_MT_import_models, G4_MT_import_animations, G4_MT_import_files,
    G4_MT_export_models, G4_MT_export_animations, G4_MT_export_files,
    G4ImporterPreferences,
    IMPORT_OT_level5_g4_character_setup,
    IMPORT_OT_level5_g4,
    IMPORT_OT_level5_g4_folder,
    IMPORT_OT_level5_g4_character_parts,
    OBJECT_OT_level5_mask_recolor,
    OBJECT_PT_level5_mask_recolor,
    OBJECT_OT_level5_load_character_g4tx,
    OBJECT_PT_level5_character_textures,
    MATERIAL_PT_level5_character,
]


if hasattr(bpy.types, "FileHandler"):
    class G4_FH_import(bpy.types.FileHandler):
        bl_idname = "G4_FH_import"
        bl_label = "Level-5 G4 Model"
        bl_import_operator = IMPORT_OT_level5_g4.bl_idname
        bl_file_extensions = ".g4md;.g4pkm"

        @classmethod
        def poll_drop(cls, context):
            return context.area is not None and context.area.type in {"VIEW_3D", "OUTLINER", "FILE_BROWSER"}

    classes.append(G4_FH_import)


def register_class_replacing_stale(cls) -> None:
    existing = getattr(bpy.types, cls.__name__, None)
    if existing is cls:
        return
    if existing is not None:
        try:
            bpy.utils.unregister_class(existing)
        except RuntimeError:
            pass
    try:
        bpy.utils.register_class(cls)
    except ValueError:
        pass


if not hasattr(g4_animation_addon, "_legacy_export_menu"):
    g4_animation_addon._legacy_export_menu = g4_animation_addon.menu_func_export
    g4_animation_addon._legacy_bank_draw = g4_animation_addon.VIEW3D_PT_level5_g4mt_bank.draw
_legacy_animation_menu = g4_animation_addon._legacy_export_menu
_legacy_animation_bank_draw = g4_animation_addon._legacy_bank_draw


def animation_export_menu(self, context):
    self.layout.menu(G4_MT_export_files.__name__)


def animation_bank_draw(self, context):
    if getattr(addon_preferences(), "legacy_animation_export", False):
        _legacy_animation_bank_draw(self, context)
        return
    actions = g4_animation_addon.imported_g4mt_family_actions(context.active_object)
    current = context.active_object.animation_data.action
    index = actions.index(current) + 1 if current in actions else 0
    self.layout.operator_menu_enum(
        g4_animation_addon.VIEW3D_OT_level5_g4mt_select_action.bl_idname, "action_name",
        text=f"{index}/{len(actions)}  {current.get('g4mt_clip_name', current.name)}", icon="ACTION",
    )


def legacy_animation_export_poll(cls, context):
    return bool(getattr(addon_preferences(), "legacy_animation_export", False))


# Keep the original exporters callable only when their preference is enabled.
g4_animation_addon.menu_func_export = animation_export_menu
g4_animation_addon.VIEW3D_PT_level5_g4mt_bank.draw = animation_bank_draw
for _export_class in (
    g4_animation_addon.EXPORT_OT_level5_g4mt,
    g4_animation_addon.EXPORT_OT_level5_g4mt_bank_family,
    g4_animation_addon.EXPORT_OT_level5_g4mt_victorytool_family,
):
    _export_class.poll = classmethod(legacy_animation_export_poll)


def register():
    for cls in classes:
        register_class_replacing_stale(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_func_import)
    g4_animation_addon.register()
    humanoid_avatar_addon.register()
    g4_port_addon.register()
    from .shading import particle_nodes
    particle_nodes.register()
    playback.ADDON_ID = ADDON_ID
    playback.register()
    if refresh_level5_outlines_on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(refresh_level5_outlines_on_load)


def unregister():
    viewport_outline.unregister()
    playback.unregister()
    from .shading import particle_nodes
    particle_nodes.unregister()
    if refresh_level5_outlines_on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(refresh_level5_outlines_on_load)
    g4_port_addon.unregister()
    humanoid_avatar_addon.unregister()
    g4_animation_addon.unregister()
    bpy.types.TOPBAR_MT_file_import.remove(menu_func_import)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
