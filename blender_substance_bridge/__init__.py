bl_info = {
    "name": "Blender-Substance Painter Bridge (4.5)",
    "author": "Perplexity",
    "version": (1, 0, 0),
    "blender": (4, 5, 0),
    "location": "Shader Editor > Nパネル > Substance Bridge",
    "description": "Substance Painterの書き出しテクスチャからBlenderマテリアルを自動構築",
    "category": "Material",
}

import bpy
import os
import re
from bpy.props import StringProperty, BoolProperty, EnumProperty, PointerProperty
from bpy.types import Operator, Panel, AddonPreferences, PropertyGroup

UDIM_RE = re.compile(r"^(.*?)[\._](1\d{3})$", re.IGNORECASE)
MAP_ALIASES = {
    "base_color": {"base_color", "basecolor", "base-colour", "base_colour", "base", "albedo", "diffuse", "basecolour"},
    "metallic": {"metallic", "metalness", "metal"},
    "roughness": {"roughness", "rough"},
    "normal_opengl": {"normal_opengl", "normal-opengl", "normal_gl", "normalgl", "opengl"},
    "normal": {"normal", "norm"},
    "height": {"height", "displacement", "disp"},
    "ao": {"mixed_ao", "ao", "ambientocclusion", "occlusion", "mixedao"},
}
VALID_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".tga", ".exr", ".bmp", ".dds"}

def norm(s: str) -> str:
    return s.strip().lower().replace(" ", "").replace("-", "_")

def normalize_map_tag(tag: str) -> str | None:
    t = norm(tag)
    for key, aliases in MAP_ALIASES.items():
        if t in aliases:
            return key
    return None

def parse_texture_filename(path: str):
    """
    Returns: (texture_set, map_key, udim_int_or_None) or None if not matched
    """
    name = os.path.splitext(os.path.basename(path))[0]
    udim = None
    m = UDIM_RE.match(name)
    if m:
        name, udim = m.group(1), int(m.group(2))
    # 区切りは「_ / 空白 / -」を許容。末尾2語タグを優先して判定し、だめなら1語タグを試す
    last_us = name.rfind("_")
    last_sp = name.rfind(" ")
    last_ds = name.rfind("-")
    i = max(last_us, last_sp, last_ds)
    if i == -1:
        return None

    # 候補1: 末尾2語（例: Base_color / Normal_OpenGL）
    key = None
    texset = None
    head = name[:i]
    j = max(head.rfind("_"), head.rfind(" "), head.rfind("-"))
    if j != -1:
        tag2 = name[j+1:]
        k2 = normalize_map_tag(tag2)
        if not k2:
            t2 = norm(tag2)
            if t2 == "normalopengl":
                k2 = "normal_opengl"
            elif t2 in {"basecolor", "base_color"}:
                k2 = "base_color"
        if k2:
            key = k2
            texset = name[:j]

    # 候補2: 末尾1語（例: Roughness / Metallic）
    if not key:
        tag1 = name[i+1:]
        k1 = normalize_map_tag(tag1)
        if not k1:
            t1 = norm(tag1)
            if t1 == "normalopengl":
                k1 = "normal_opengl"
            elif t1 in {"basecolor", "base_color"}:
                k1 = "base_color"
        if k1:
            key = k1
            texset = name[:i]

    if not key or texset is None:
        return None
    return texset, key, udim

def scan_export_directory(dirpath: str):
    """
    返り値:
    {
      texset_name(str): {
        map_key(str): {
          "files": [ (filepath, udim_or_None), ... ]
        },
        ...
      },
      ...
    }
    """
    result = {}
    if not dirpath or not os.path.isdir(dirpath):
        return result
    for root, _, files in os.walk(dirpath):
        for fn in files:
            ext = os.path.splitext(fn)[1].lower()
            if ext not in VALID_EXTS:
                continue
            path = os.path.join(root, fn)
            p = parse_texture_filename(path)
            if not p:
                continue
            texset, key, udim = p
            bucket = result.setdefault(texset, {})
            entry = bucket.setdefault(key, {"files": []})
            entry["files"].append((path, udim))
    # 安定化: UDIMがあれば番号でソート
    for texset, maps in result.items():
        for key, data in maps.items():
            files = data["files"]
            if any(u is not None for _, u in files):
                files.sort(key=lambda x: (9999 if x[1] is None else x[1], x[0].lower()))
            else:
                files.sort(key=lambda x: x[0].lower())
    return result

def ensure_nodes(mat: bpy.types.Material):
    if not mat.use_nodes:
        mat.use_nodes = True
    nt = mat.node_tree
    nodes = nt.nodes
    links = nt.links
    out = next((n for n in nodes if n.type == 'OUTPUT_MATERIAL'), None)
    if not out:
        out = nodes.new("ShaderNodeOutputMaterial")
        out.location = (600, 0)
    bsdf = next((n for n in nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if not bsdf:
        bsdf = nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.location = (200, 0)
        links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return nt, nodes, links, bsdf, out

def reset_material_nodes(mat: bpy.types.Material):
    nt, nodes, links, _, _ = ensure_nodes(mat)
    # 既存ノードを全削除
    for n in list(nodes):
        nodes.remove(n)
    # 出力とプリンシプルを作り直す
    out = nodes.new("ShaderNodeOutputMaterial")
    out.location = (600, 0)
    bsdf = nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (200, 0)
    links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return nt, nodes, links, bsdf, out

_image_cache = {}

def load_single_image(path: str, colorspace: str):
    key = (path, colorspace)
    img = _image_cache.get(key)
    if img and img.users >= 0:
        return img
    img = bpy.data.images.load(path, check_existing=True)
    img.colorspace_settings.name = colorspace
    _image_cache[key] = img
    return img

def load_udim_image(files_with_udim: list[tuple[str, int | None]], name: str, colorspace: str):
    # UDIMタイルのみ採用、それ以外は単独扱い
    tiles = [(p, u) for p, u in files_with_udim if u is not None]
    if not tiles:
        # フォールバック: 単独画像
        return load_single_image(files_with_udim[0][0], colorspace)
    # キャッシュキー: すべてのタイルパス + colorspace
    key = tuple(sorted((p, int(u)) for p, u in tiles)) + (colorspace,)
    if key in _image_cache:
        return _image_cache[key]
    img = bpy.data.images.new(name=name, width=0, height=0, alpha=True, float_buffer=False, tiled=True)
    img.colorspace_settings.name = colorspace
    # 既定の1001タイルが自動で作られる場合があるので整理
    for t in list(img.tiles):
        img.tiles.remove(t)
    for path, udim in tiles:
        tile = img.tiles.new(int(udim))
        tile.filepath = path
    _image_cache[key] = img
    return img

def add_tex_node(nodes, image, x, y):
    node = nodes.new("ShaderNodeTexImage")
    node.image = image
    node.location = (x, y)
    if image.colorspace_settings.name.lower().startswith("non"):
        node.image.colorspace_settings.name = "Non-Color"
    else:
        node.image.colorspace_settings.name = "sRGB"
    node.interpolation = 'Smart'
    return node

def build_material_from_maps(mat: bpy.types.Material, texset: str, maps: dict, *, clean_build: bool = False, normal_bump_priority: str = "normal"):
    nt, nodes, links, bsdf, out = (reset_material_nodes(mat) if clean_build else ensure_nodes(mat))
    x0 = -1200
    y = 400

    # Base Color
    base_img = None
    if "base_color" in maps:
        files = maps["base_color"]["files"]
        base_img = load_udim_image(files, f"{texset}_BaseColor", "sRGB")
        base_node = add_tex_node(nodes, base_img, x0, y)
        base_out = base_node.outputs["Color"]
    else:
        base_out = None

    # AO
    if "ao" in maps and base_out is not None:
        files = maps["ao"]["files"]
        ao_img = load_udim_image(files, f"{texset}_AO", "Non-Color")
        ao_node = add_tex_node(nodes, ao_img, x0, y - 220)
        mix = nodes.new("ShaderNodeMixRGB")
        mix.blend_type = 'MULTIPLY'
        mix.inputs["Fac"].default_value = 1.0
        mix.location = (x0 + 250, y - 110)
        links.new(ao_node.outputs["Color"], mix.inputs["Color1"])
        links.new(base_out, mix.inputs["Color2"])
        links.new(mix.outputs["Color"], bsdf.inputs["Base Color"])
    elif base_out is not None:
        links.new(base_out, bsdf.inputs["Base Color"])

    # Roughness
    if "roughness" in maps:
        files = maps["roughness"]["files"]
        rough_img = load_udim_image(files, f"{texset}_Roughness", "Non-Color")
        rough_node = add_tex_node(nodes, rough_img, x0, y - 460)
        links.new(rough_node.outputs["Color"], bsdf.inputs["Roughness"])

    # Metallic
    if "metallic" in maps:
        files = maps["metallic"]["files"]
        metal_img = load_udim_image(files, f"{texset}_Metallic", "Non-Color")
        metal_node = add_tex_node(nodes, metal_img, x0, y - 700)
        links.new(metal_node.outputs["Color"], bsdf.inputs["Metallic"])

    # Normal / Bump（Height）優先制御
    normal_key = "normal_opengl" if "normal_opengl" in maps else ("normal" if "normal" in maps else None)
    has_normal = normal_key is not None
    has_bump = "height" in maps

    nmap = None
    bump = None

    # 準備だけ先に
    if has_normal:
        files = maps[normal_key]["files"]
        nrm_img = load_udim_image(files, f"{texset}_Normal", "Non-Color")
        nrm_node = add_tex_node(nodes, nrm_img, x0, y - 940)
        nmap = nodes.new("ShaderNodeNormalMap")
        nmap.space = 'TANGENT'
        nmap.uv_map = ""
        nmap.inputs["Strength"].default_value = 1.0
        nmap.location = (x0 + 250, y - 940)
        links.new(nrm_node.outputs["Color"], nmap.inputs["Color"])

    if has_bump:
        files = maps["height"]["files"]
        h_img = load_udim_image(files, f"{texset}_Height", "Non-Color")
        h_node = add_tex_node(nodes, h_img, x0, y - 1180)
        bump = nodes.new("ShaderNodeBump")
        bump.inputs["Strength"].default_value = 0.2
        bump.inputs["Distance"].default_value = 0.1
        bump.invert = False
        bump.location = (x0 + 250, y - 1180)
        links.new(h_node.outputs["Color"], bump.inputs["Height"])

    # 優先度に従って接続
    if has_normal and has_bump:
        if normal_bump_priority == "normal":
            # ノーマル優先: ノーマルのみ接続
            links.new(nmap.outputs["Normal"], bsdf.inputs["Normal"])
        else:
            # バンプ優先: バンプのみ接続
            links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    elif has_normal:
        links.new(nmap.outputs["Normal"], bsdf.inputs["Normal"])
    elif has_bump:
        links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])

    # 整理: レイアウト調整は最小限
    mat.preview_render_type = 'SPHERE'

def find_materials_by_name(texset: str) -> list[bpy.types.Material]:
    key = norm(texset)
    found = []
    for m in bpy.data.materials:
        if norm(m.name) == key:
            found.append(m)
    return found

def create_material_named(texset: str) -> bpy.types.Material:
    mat = bpy.data.materials.new(name=texset)
    mat.use_nodes = True
    return mat

def collect_selected_materials() -> set[bpy.types.Material]:
    mats = set()
    ctx = bpy.context
    for obj in ctx.selected_objects:
        if not hasattr(obj.data, "materials"):
            continue
        for m in obj.data.materials:
            if m:
                mats.add(m)
    return mats

class BSB_Preferences(AddonPreferences):
    bl_idname = "blender_substance_bridge"

    export_dir: StringProperty(
        name="デフォルトExportフォルダ",
        subtype='DIR_PATH',
        default=r"C:\Users\User\Documents\Adobe\Adobe Substance 3D Painter\export",
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "export_dir")

class BSB_Settings(PropertyGroup):
    directory: StringProperty(
        name="Exportフォルダ",
        subtype='DIR_PATH',
        default="",
    )
    selected_only: BoolProperty(
        name="選択オブジェクトのみ",
        default=True,
    )
    create_missing: BoolProperty(
        name="マテリアルが無ければ作成",
        default=True,
    )
    clean_build: BoolProperty(
        name="クリーンな状態で構築",
        description="既存ノードを消去してから再構築します",
        default=False,
    )
    normal_bump_priority: EnumProperty(
        name="法線とバンプの優先",
        description="両方ある場合の適用優先度",
        items=(
            ("normal", "ノーマル優先", "ノーマルマップを優先します"),
            ("bump", "バンプ優先", "バンプ（Height）を優先します"),
        ),
        default="normal",
    )

class BSB_OT_build_from_export(Operator):
    bl_idname = "bsb.build_from_export"
    bl_label = "Substanceテクスチャから構築"
    bl_description = "指定フォルダ内のテクスチャを走査し、マテリアルを自動構築します"
    bl_options = {'REGISTER', 'UNDO'}

    directory: StringProperty(
        name="Exportフォルダ",
        subtype='DIR_PATH',
        default="",
    )
    selected_only: BoolProperty(
        name="選択オブジェクトのみ",
        default=True,
    )
    create_missing: BoolProperty(
        name="マテリアルが無ければ作成",
        default=True,
    )
    clean_build: BoolProperty(
        name="クリーンな状態で構築",
        description="既存ノードを消去してから再構築します",
        default=False,
    )
    normal_bump_priority: EnumProperty(
        name="法線とバンプの優先",
        description="両方ある場合の適用優先度",
        items=(
            ("normal", "ノーマル優先", "ノーマルマップを優先します"),
            ("bump", "バンプ優先", "バンプ（Height）を優先します"),
        ),
        default="normal",
    )

    # ポップアップは使わず、パネル側の設定（Scene.bsb_settings）を参照して実行

    def execute(self, context):
        settings = getattr(context.scene, "bsb_settings", None)
        prefs = context.preferences.addons[__name__].preferences if __name__ in context.preferences.addons else None

        # 参照元の決定（パネル設定が優先）
        dirpath = (settings.directory if settings and settings.directory else (prefs.export_dir if prefs else ""))
        selected_only = settings.selected_only if settings else True
        create_missing = settings.create_missing if settings else True
        clean_build = settings.clean_build if settings else False
        normal_bump_priority = settings.normal_bump_priority if settings else "normal"
        if not dirpath or not os.path.isdir(bpy.path.abspath(dirpath)):
            self.report({'ERROR'}, "有効なExportフォルダを指定してください")
            return {'CANCELLED'}
        dirpath = bpy.path.abspath(dirpath)
        catalog = scan_export_directory(dirpath)
        if not catalog:
            self.report({'WARNING'}, "対応するテクスチャが見つかりませんでした")
            return {'CANCELLED'}

        target_mats = collect_selected_materials() if selected_only else set(bpy.data.materials)
        target_keys = {norm(m.name) for m in target_mats}
        built = 0
        created = 0

        # 既存マテリアルを優先して構築
        for texset, maps in catalog.items():
            key = norm(texset)
            mats = [m for m in target_mats if norm(m.name) == key]
            if not mats and create_missing:
                mat = create_material_named(texset)
                mats = [mat]
                created += 1
            for mat in mats:
                build_material_from_maps(
                    mat,
                    texset,
                    maps,
                    clean_build=clean_build,
                    normal_bump_priority=normal_bump_priority,
                )
                built += 1

        self.report({'INFO'}, f"構築:{built}件 / 新規作成:{created}件")
        return {'FINISHED'}

class BSB_PT_panel(Panel):
    bl_label = "Substance Bridge"
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "Substance"
    bl_context = "shader"

    def draw(self, context):
        layout = self.layout
        prefs = context.preferences.addons[__name__].preferences if __name__ in context.preferences.addons else None
        col = layout.column(align=True)
        if prefs:
            col.prop(prefs, "export_dir")
        col.separator()
        # シーン設定を表示（未初期化時は安全にガード）
        settings = getattr(context.scene, "bsb_settings", None)
        if settings:
            col.prop(settings, "directory")
            col.prop(settings, "selected_only")
            col.prop(settings, "create_missing")
            col.prop(settings, "clean_build")
            col.prop(settings, "normal_bump_priority")
            if prefs and not settings.directory:
                col.label(text=f"未設定: プリファレンス既定 {prefs.export_dir}")
        else:
            col.label(text="アドオンを再読み込みしてください（設定を初期化）")
        col.separator()
        col.operator(BSB_OT_build_from_export.bl_idname, text="構築", icon='MATERIAL')

class BSB_PT_view3d_panel(Panel):
    bl_label = "Substance Bridge"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Substance"

    def draw(self, context):
        layout = self.layout
        prefs = context.preferences.addons[__name__].preferences if __name__ in context.preferences.addons else None
        col = layout.column(align=True)
        if prefs:
            col.prop(prefs, "export_dir")
        col.separator()
        settings = getattr(context.scene, "bsb_settings", None)
        if settings:
            col.prop(settings, "directory")
            col.prop(settings, "selected_only")
            col.prop(settings, "create_missing")
            col.prop(settings, "clean_build")
            col.prop(settings, "normal_bump_priority")
            if prefs and not settings.directory:
                col.label(text=f"未設定: プリファレンス既定 {prefs.export_dir}")
        else:
            col.label(text="アドオンを再読み込みしてください（設定を初期化）")
        col.separator()
        col.operator(BSB_OT_build_from_export.bl_idname, text="構築", icon='MATERIAL')

classes = (
    BSB_Preferences,
    BSB_Settings,
    BSB_OT_build_from_export,
    BSB_PT_panel,
    BSB_PT_view3d_panel,
)

def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.bsb_settings = PointerProperty(type=BSB_Settings)

def unregister():
    del bpy.types.Scene.bsb_settings
    for c in reversed(classes):
        bpy.utils.unregister_class(c)

if __name__ == "__main__":
    register()


