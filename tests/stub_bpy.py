"""Minimal bpy stand-in so the add-on's pure logic can be tested off-Blender."""
import sys, types
from types import SimpleNamespace

bpy = types.ModuleType("bpy")
for sub in ("props", "types", "utils", "app", "path"):
    setattr(bpy, sub, types.ModuleType("bpy." + sub))
bpy.app.handlers = types.ModuleType("bpy.app.handlers")

for name in ("BoolProperty", "CollectionProperty", "EnumProperty", "IntProperty",
             "PointerProperty", "StringProperty"):
    setattr(bpy.props, name, lambda **kw: None)

class _Base:
    pass

for name in ("AddonPreferences", "Operator", "Panel", "PropertyGroup", "UIList",
             "WindowManager"):
    setattr(bpy.types, name, _Base)

bpy.app.handlers.persistent = lambda f: f
bpy.app.handlers.save_pre = []
bpy.app.handlers.save_post = []
bpy.app.handlers.load_post = []
bpy.app.timers = SimpleNamespace(register=lambda *a, **k: None,
                                 unregister=lambda *a, **k: None,
                                 is_registered=lambda *a: False)
bpy.data = SimpleNamespace(filepath="")
bpy.context = SimpleNamespace()          # no .preferences -> _prefs() returns None
bpy.path.abspath = lambda p: p

for module, key in ((bpy, "bpy"), (bpy.props, "bpy.props"), (bpy.types, "bpy.types"),
                    (bpy.utils, "bpy.utils"), (bpy.app, "bpy.app"),
                    (bpy.app.handlers, "bpy.app.handlers"), (bpy.path, "bpy.path")):
    sys.modules[key] = module


def default_prefs(**overrides):
    """A stand-in for the AddonPreferences instance."""
    values = dict(
        enabled=True, trigger_mode="INCREMENTAL", delay_seconds=2,
        archive_backups=True, keep_backups=1,
        archive_increments=True, keep_increments=0,
        compression="LZMA", compress_level=9, transcode=True,
        max_archive_mb=1024, delete_source=True,
        verify_archive=True, verify_crc=True,
        use_subfolder=False, subfolder_name="_archive",
        force_uncompressed=False, verbose=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)
