"""Draw what the surface of a 3D model is like into texture maps that share one layout."""
import functools
import io
import json
import struct
import warnings

import bpy
import numpy as np
from mathutils import Matrix
from PIL import Image

import glb
import unwrap

RAYS = {"draft": 16, "fast": 64, "clean": 256, "finest": 1024}      # for each pixel of the occlusion
# Rays where a pixel only takes over a value. Flat colours are exact with fewer, but an edge in a picture gets as many
# steps from light to dark as there are rays, and needs these to look smooth.
FEW = 16
THIN = 1e-6         # of the model's size: the step on which Shape joins points into one
SLIVER = 0.1        # of its longest side: a triangle that rounding made out of a line is lower
INSET = 0.01        # of a pixel: a middle that lies closer to a side may be left out by Blender, so it does not count
MOST_LAYERS = 16    # times that a layout kept on request may cover the picture
SAME = 1e-5         # of the model's size: rounding may put surfaces of the very same place this far apart
MOST_PICTURE = 8192 * 8192      # pixels of a picture in the model: memory follows their number, not the longer side
# The kinds of picture that are opened, besides PNG, which _measure reads itself. Pillow tells the size of these without
# decoding them, and Blender opens no more than that. Any other kind is refused, also a sound one: an AVIF, DDS or JPEG
# 2000 can say less than Blender then opens, and Pillow does not read an HDR or EXR.
MEASURED = ("JPEG", "WEBP", "BMP", "PSD", "SGI", "TGA", "TIFF")
SLIGHT = 0.0005     # of the surface: a smaller share reads as 0.0%, and is not worth a warning
MARK = -1.0         # no colour and no value is below zero, so what still holds it was not drawn


def covers(flat, size, inset=0.0):
    """How many triangles lie over each pixel's middle, rows from the top. Inset draws their sides in, in pixels."""
    times = np.zeros((size, size), np.int32)
    for _, x, y in unwrap._cover(_draw_in(flat * size, inset) - 0.5):
        np.add.at(times, (size - 1 - y, x), 1)
    return times


def _draw_in(spots, inset):
    """The triangles with each side moved inwards by inset. One that is too small for that becomes a point."""
    if not inset:
        return spots
    # towards the middle of the circle inside, which is equally far from all three sides
    sides = np.linalg.norm(np.roll(spots, -1, 1) - np.roll(spots, -2, 1), axis=2)
    around = np.maximum(sides.sum(1), 1e-300)
    middle = (spots * sides[:, :, None]).sum(1) / around[:, None]
    radius = 2 * unwrap._areas(spots) / around
    share = np.maximum(1 - inset / np.maximum(radius, 1e-300), 0)
    return middle[:, None] + (spots - middle[:, None]) * share[:, None, None]


def own_layout(model, shape, size, keep=False):
    """The file's own places for the corners, from the bottom left, and how many pixels more than one surface uses.

    None and the reason when the layout is not clean. That has no tolerance: a small share of a model can be its eye or
    its lettering. With keep, only a layout that nothing can be drawn on is turned down."""
    places = [model.spots(part, {}) for part in model.parts]
    if any(spots is None for spots in places):
        return None, "a part of this model has no layout to keep" if keep else "a part has no layout"
    flat = np.concatenate([spots[part.corners] for spots, part in zip(places, model.parts)])[shape.whole]
    outside = int((~((flat >= 0) & (flat <= 1)).all(2)).sum())          # a corner that is not a number is outside too
    if outside:
        why = _count(outside, "corner lies", "corners lie") + " outside the picture"
        return None, why + ", where nothing can be drawn" * keep
    if not keep and any(_elsewhere(model, part) for part in model.parts):
        return None, "a picture is turned, moved or scaled, or uses another layout"
    flat = flat * (1, -1) + (0, 1)          # glTF counts from the top
    # Counting looks at each pixel of each triangle, which takes hours when every wall of a large model uses the whole
    # picture. The areas say beforehand how much that is, so the pixels are bounded here: by one picture, or by
    # MOST_LAYERS with keep. At 4096 pixels, 16 layers take 2.5 seconds as 32 triangles and 4.2 as a million. A triangle
    # that is a line in space takes part, since its place in the layout is looked at like any other.
    # unwrap._cover also pays for each row of pixels that a triangle crosses, about 12 million a second. There are at
    # most as many as triangles times the size, and a new layout can have the same, since long thin surfaces are the
    # model's own shape. So no layout is turned down for them: 100,000 upright strips take 33.5 seconds at 4096 pixels.
    # All these are for one count. A bake makes three to eight: the fewest with keep, the most when auto counts the old
    # layout, makes a new one and then looks whether keep would have served.
    layers = unwrap._areas(flat).sum()
    if keep and layers > MOST_LAYERS:
        return None, f"the surfaces of the layout add up to more than {MOST_LAYERS} times the picture"
    if not keep and layers > 1.001:         # a layout that fills the picture can be a hair larger by rounding
        return None, "the surfaces of the layout cover more than the picture, so some lie on each other"
    if not keep:        # after the areas: where whole parts lie on each other, room for a few surfaces mends nothing
        bare = int((_has_surface(model, shape) & (unwrap._areas(flat * size) <= 1e-9)).sum())   # the limit of _cover
        if bare:
            return None, _count(bare, "surface has", "surfaces have") + " no room in the layout"
    shared = shared_pixels(flat, size)
    if keep:
        return flat, shared
    if shared:
        return None, _count(shared, "pixel is", "pixels are") + " used by more than one surface"
    # As in the bake, which has to find a pixel as well: drawn in, and without the lines.
    if not covers(flat[_is_drawn(model, shape)], size, INSET).any():
        return None, "the layout is smaller than a pixel at this size"
    return flat, shared


def shared_pixels(flat, size):
    """How many pixels have their middle on more than one triangle."""
    return int((covers(flat, size) > 1).sum())


def can_be_kept(model, shape, size):
    """Whether a layout that is not clean would still serve with keep.

    Surfaces that share a pixel then show the same, so they need the same material, no colours of their own at the
    corners and no picture on another layout. And nothing that is seen may be left without a pixel."""
    if len(set(_looks(model))) > 1 or any("COLOR_0" in part.primitive["attributes"] or any(map(glb._layer, infos))
                                          for part in model.parts for infos in [_pictures(model, part)]):
        return False
    flat, _ = own_layout(model, shape, size, keep=True)
    return flat is not None and tiny(model, shape, without_lines(model, shape, flat)[0], flat, size)[1] < SLIGHT


def mixed_pixels(model, drawn, flat, size):
    """How many pixels have their middle on triangles that would be drawn differently there, by their materials.

    Lines are not in flat and do not count."""
    looks = np.repeat(np.array(_drawn_looks(model), np.int32), [len(part.corners) for part in model.parts])[drawn]
    if len(np.unique(looks)) < 2:
        return 0
    low, high = np.full((size, size), len(model.parts), np.int32), np.full((size, size), -1, np.int32)
    for number, x, y in unwrap._cover(flat * size - 0.5):
        np.minimum.at(low, (y, x), looks[number])
        np.maximum.at(high, (y, x), looks[number])
    return int((high > low).sum())


def _looks(model):
    """A number for the material of each part. Materials that differ only in their name have the same."""
    numbers = {}
    return [numbers.setdefault(json.dumps({key: value for key, value in model._material(part.primitive).items()
                                           if key != "name"}, sort_keys=True), len(numbers)) for part in model.parts]


def _drawn_looks(model):
    """A number for each part, the same for all whose materials give the same maps.

    Only what dress and matter read counts, with what the format says where a material is silent. A material also holds
    bumps, glow and notes, which stay as they are for each part."""
    numbers, found = {}, []
    for part in model.parts:
        material, matter = model._material(part.primitive), model.matter(part)
        holder, picture, factor = glb._slot(material)
        colour, shade = holder.get(factor, [1, 1, 1, 1]), _way(model, part, matter.shade)
        glass = material.get("extensions", {}).get("KHR_materials_transmission") or {}
        passes = glass.get("transmissionFactor") or 0
        look = [colour[:3], _way(model, part, holder.get(picture)),
                model.see_through(part.primitive) and [colour[3:], matter.cutoff],      # opacity counts nowhere else
                matter.glossy, matter.rough, matter.metal, _way(model, part, matter.shine),
                shade and [shade, matter.strength],
                passes and [passes, _way(model, part, glass.get("transmissionTexture"))]]
        same = json.dumps(json.loads(json.dumps(look), parse_int=float))        # 1 is 1.0
        found.append(numbers.setdefault(same, len(numbers)))
    return found


def _way(model, part, info):
    """Which picture info names and how it is read, or None when the part has no layout for it: then it is not read."""
    if not info or info.get("index") is None or f"TEXCOORD_{glb._layer(info)}" not in part.primitive["attributes"]:
        return None
    turn = info.get("extensions", {}).get("KHR_texture_transform", {})
    texture = model.json["textures"][info["index"]]
    source, number = glb._source(texture), texture.get("sampler")
    files = [image.get("uri", image.get("bufferView")) for image in model.json.get("images", [])]
    sampler = {} if number is None else model.json["samplers"][number]
    return [None if source is None else files.index(files[source]), glb._layer(info), turn.get("offset", [0, 0]),
            turn.get("rotation", 0), turn.get("scale", [1, 1]), sampler.get("wrapS", 10497),
            sampler.get("wrapT", 10497), sampler.get("magFilter") == 9728]


def detail(model, drawn, flat, pictures):
    """For each part with a picture of its colour, how many pixels of it the part shows, and its share of the maps.

    From sizes only: pictures is what check_pictures returned. A pixel that is shown twice counts twice. A part that
    shows more than a number can hold is left out."""
    areas = np.zeros(len(drawn))
    areas[drawn] = unwrap._areas(flat)
    ends, found = np.cumsum([len(part.corners) for part in model.parts])[:-1], []
    for part, own, room in zip(model.parts, np.split(drawn, ends), np.split(areas, ends)):
        info = _pictures(model, part, colour=True)
        spots = model.spots(part, info[0]) if info else None
        size, ways = (None, None) if spots is None else pictures[info[0]["index"]]
        if size:            # a null in place of a number names no picture
            spots = np.where(np.equal(ways, 33071), np.clip(spots, 0, 1), spots)    # past its edge it only goes on
            held = unwrap._areas(spots[part.corners[own]] * size).sum()
            if np.isfinite(held):
                found.append((float(held), float(room[own].sum())))
    return found


def _more_than_lines(model, shape):
    """Which of the triangles that shape has kept are more than a line."""
    points, across = standing(model, shape)
    height, longest = _heights(points / across)
    return (height > THIN) | _stout(height, longest)        # one stray piece makes all others small


def _heights(points):
    """How high each triangle stands on its longest side, and how long that side is."""
    longest = np.linalg.norm(points - np.roll(points, 1, 1), axis=2).max(1)
    a, b, c = points.transpose(1, 0, 2)
    return np.linalg.norm(np.cross(b - a, c - a), axis=1) / np.maximum(longest, 1e-300), longest


def _stout(height, longest):
    """Which triangles are too high for their length to be a line that rounding has bent."""
    return height > SLIVER * longest


def _has_surface(model, shape):
    """Which triangles are more than a line that the rounding of the points in the file has bent."""
    # Rounding was seen to make a flat triangle 0.9 steps high at most, so a long one below two steps is no surface that
    # the file can hold. A short one is: the faces of a small box can be a single step wide.
    steps = _steps(model, shape) / standing(model, shape)[1]
    height, longest = _heights(shape.points[shape.corners])         # with the points that Shape joined into one
    return (height > THIN) & ((height > 2 * steps) | _stout(height, longest))


def _is_drawn(model, shape):
    """Which of the triangles that shape has kept go into the maps: all but those that are only a line.

    Not as _has_surface has it, which is about the room that a triangle needs: it passes over the strips of a sheet."""
    # The size of the model alone is no measure: a small first copy, or a large scene, makes a real strip look like a
    # line. So one that is higher than rounding can bend a line is drawn as well.
    return _more_than_lines(model, shape) | (_heights(standing(model, shape)[0])[0] > 2 * _steps(model, shape))


def _steps(model, shape):
    """The step of the file for each triangle that shape has kept, where it stands, in the units of the file."""
    steps = [np.linalg.norm(abs(_place(part)[:3, :3]) @ _step(model, part)) for part in model.parts]
    return np.repeat(steps, [len(part.corners) for part in model.parts])[shape.whole]


def _step(model, part):
    """How far apart two numbers are that the file can hold for the points of this part, along each axis."""
    stored = model.json["accessors"][part.primitive["attributes"]["POSITION"]]
    kind = np.dtype(glb.KINDS[stored["componentType"]])
    if kind.kind == "f":        # the steps grow with the distance from the origin
        return np.spacing(abs(part.points).max(0).astype(np.float32))
    return np.full(3, 1 / np.iinfo(kind).max if stored.get("normalized") else 1.0)


def _place(part):
    """Where the part stands, as Shape has it: one that is pressed flat or to a point is taken as it is stored."""
    return part.place if abs(np.linalg.det(part.place[:3, :3])) > 0 else np.eye(4)


def standing(model, shape):
    """The corners of the triangles that shape has kept, in its order, where they stand, and the model's longest side.

    Both are in the units of the file."""
    points = [(part.points @ _place(part)[:3, :3].T + _place(part)[:3, 3])[part.corners] for part in model.parts]
    points = np.concatenate(points)[shape.whole]
    return points, max(np.ptp(points, (0, 1)).max(), 1e-300)


def _count(number, one, many):
    return f"{number} {one if number == 1 else many}"


def _elsewhere(model, part):
    """Whether a picture that goes into the maps lies on this part in another way than its first layout says."""
    return any(glb._layer(info) or "KHR_texture_transform" in info.get("extensions", {})
               for info in _pictures(model, part))


def _pictures(model, part, colour=False):
    """What the material says about the pictures that go into the maps, or only about that of the colour."""
    holder, picture, _ = glb._slot(model._material(part.primitive))
    matter = model.matter(part)
    return [info for info in (holder.get(picture), *(() if colour else (matter.shine, matter.shade))) if info]


def tiny(model, shape, drawn, flat, size):
    """How many pieces have no pixel that the bake has to draw, and their share of the surface.

    Only the triangles that without_lines has left in drawn count: no size gives a line a pixel."""
    real = drawn[shape.whole]
    label, flat = shape.pieces(flat)[0][real], flat[real]
    seen = np.zeros(label.max() + 1, bool)
    for number, _, _ in unwrap._cover(_draw_in(flat * size, INSET) - 0.5):
        seen[label[number]] = True
    points, across = standing(model, shape)
    height, longest = _heights(points[real] / across)
    areas, missed = height * longest, ~seen[label]
    return len(np.unique(label[missed])), round(float(areas[missed].sum() / areas.sum()), 4)


def without_lines(model, shape, flat):
    """The triangles that are drawn, as shape.whole has them for all triangles of the file, and their places in flat.

    A line cannot be seen, but Blender would draw it black in every map where it has room in the layout, and a pixel
    wider than it is: a dark seam in the middle of a piece. A pixel that nobody draws takes over its neighbours."""
    real, drawn = _is_drawn(model, shape), shape.whole.copy()
    drawn[drawn] = real
    return drawn, flat[real]


def stage(model, drawn, flat):
    """The model as one object for the bake, and around it the other copies of its meshes, which only shade it.

    Each triangle has three points of its own. Returns the object; order, which says for each triangle of flat which of
    its corners comes first, second and third; and each Blender mesh with the triangles that it holds."""
    local = np.concatenate([part.points[part.corners] for part in model.parts])[drawn]
    told = [model.normals(part) for part in model.parts]
    told = np.concatenate([np.zeros((len(part.corners), 3, 3)) if rows is None else rows[part.corners]
                           for part, rows in zip(model.parts, told)])[drawn]
    points, order = np.empty_like(local), np.tile(np.arange(3), (len(local), 1))
    copies = []
    for own, place, others in _arrange(model, drawn, local):
        points[own] = local[own] @ place[:3, :3].T + place[:3, 3]
        told[own] = told[own] @ np.linalg.inv(place[:3, :3])        # a stretched surface faces another way than a point
        if np.linalg.det(place[:3, :3]) < 0:        # a mirrored triangle would face inwards
            order[own] = order[own][:, ::-1]
        if others:
            copies.append((own, others))
    points, told = (np.take_along_axis(rows, order[:, :, None], 1) for rows in (points, told))
    mesh = _loose("bake", points)
    unwrap._write(mesh.uv_layers.new(name=unwrap.LAYOUT).uv, "vector", np.take_along_axis(flat, order[:, :, None], 1))
    # As a list of its own, since Blender's call for normals rounds them and is much slower.
    unwrap._write(mesh.attributes.new("custom_normal", "FLOAT_VECTOR", "CORNER").data, "vector", _facing(points, told))
    mesh.update()
    thing = bpy.data.objects.new("bake", mesh)
    bpy.context.scene.collection.objects.link(thing)
    meshes = [(mesh, slice(None))]
    for own, others in copies:
        # From the points in the file: those of the first copy have lost their small steps when it is a tiny one.
        fit = _unit(local[own].min((0, 1)), local[own].max((0, 1)))
        rows = np.take_along_axis(local[own] @ fit[:3, :3].T + fit[:3, 3], order[own][:, :, None], 1)
        meshes.append((_loose("copy", rows), own))
        for place in others:
            other = bpy.data.objects.new("copy", meshes[-1][0])
            other.parent = thing            # which stands at the origin. Without a parent Blender drops a slant
            other.matrix_parent_inverse = Matrix(place @ np.linalg.inv(fit))
            bpy.context.scene.collection.objects.link(other)
    return thing, order, meshes


def _arrange(model, drawn, local):
    """Where everything stands for the occlusion: for each mesh its triangles, the place of the copy that is baked, and
    the places of the copies that only shade.

    What the file shows together is one unit in size. That can differ from the size that standing gives, which knows
    only the first copy of each mesh and also counts what bones hold or another scene shows. A mesh that bones hold or
    that is not shown stands alone, one unit in size as well."""
    shown, first = model.stands(shown=True), {part.mesh: _place(part) for part in model.parts}
    owner = np.repeat([part.mesh for part in model.parts], [len(part.corners) for part in model.parts])[drawn]
    numbers, starts = np.unique(owner, return_index=True)           # the triangles of a mesh follow each other
    meshes, boxes = [], []
    for number, start, end in zip(numbers, starts, [*starts[1:], len(owner)]):
        # Pressed flat or to a point is no place, as in Shape: such a copy shows nothing, so it shades nothing either.
        copies = [(place, held) for place, held in shown.get(number, [])
                  if held or abs(np.linalg.det(place[:3, :3])) > 0]
        places = [place for place, held in copies if not held]
        # triangles, stored place, places of its copies, whether it is baked at the first of them, whether it is shown
        meshes.append((slice(start, end), first[number], places, bool(copies) and not copies[0][1], bool(copies)))
        for place in places:
            stood = local[start:end] @ place[:3, :3].T + place[:3, 3]
            boxes.append((stood.min((0, 1)), stood.max((0, 1))))
    whole = _unit(np.min([low for low, _ in boxes], 0), np.max([high for _, high in boxes], 0)) if boxes else np.eye(4)
    side = int(np.ceil((len(meshes) + 1) ** (1 / 3)))
    alone = 0
    for own, place, places, free, seen in meshes:
        places = [whole @ other for other in places]
        if free:
            yield own, places[0], places[1:]
            continue
        place = np.eye(4) if seen else place        # bones do not mind where the node stands
        stood = local[own] @ place[:3, :3].T + place[:3, 3]
        alone += 1          # the first spot of the grid belongs to what is shown together
        spot = 3.0 * np.array(np.unravel_index(alone, (side,) * 3))         # further apart than any reach
        yield own, _unit(stood.min((0, 1)), stood.max((0, 1)), spot) @ place, places


def _unit(low, high, spot=0.0):
    """The move that makes this box one unit long and lets it begin at the spot."""
    move = np.eye(4) / ((high - low).max() or 1)
    move[:3, 3], move[3, 3] = spot - low * move[0, 0], 1
    return move


def _facing(points, told):
    """The direction at each corner: what the file has told, or that of the triangle where this cannot be used."""
    a, b, c = points.transpose(1, 0, 2)
    flat, told = _one_long(np.cross(b - a, c - a))[:, None], _one_long(told)
    # The rays start along this direction. One that points to the back would find the inside of the model.
    return np.where((told * flat).sum(2, keepdims=True) > 0, told, flat)


def _one_long(rows):
    """The directions with the length one. Those without a length stay as they are."""
    return rows / np.maximum(np.linalg.norm(rows, axis=-1, keepdims=True), 1e-300)


def _loose(name, points):
    """A Blender mesh of triangles that share no points."""
    mesh, count = bpy.data.meshes.new(name), 3 * len(points)
    mesh.vertices.add(count)
    unwrap._write(mesh.vertices, "co", points)
    mesh.loops.add(count)
    mesh.loops.foreach_set("vertex_index", np.arange(count, dtype=np.int32))
    mesh.polygons.add(count // 3)
    mesh.polygons.foreach_set("loop_start", np.arange(0, count, 3, np.int32))
    mesh.update(calc_edges=True)
    return mesh


def check_pictures(model):
    """Refuse a picture with too many pixels before dress opens it. Only the pictures that dress opens count.

    Returns for each its size and how it goes on past its edges."""
    seen = {None: (None, None)}         # what a null stands for is up to dress
    for part in model.parts:
        matter, (holder, colour, _) = model.matter(part), glb._slot(model._material(part.primitive))
        for info in (holder.get(colour), matter.shine, matter.shade, matter.glass):
            if info is None or f"TEXCOORD_{glb._layer(info)}" not in part.primitive["attributes"]:
                continue        # without its layout a picture is not opened
            if info.get("index") not in seen:
                seen[info["index"]] = _check_picture(model, info["index"])
    return seen


def _check_picture(model, number):
    (content, ways, _), source = model.picture(number), glb._source(model.json["textures"][number])
    return _measure(io.BytesIO(content), model.json["images"][source].get("name") or f"picture {source + 1}"), ways


def check_files():
    """The same for the pictures next to an OBJ that was just opened. All count: _check_pictures opens them all.

    It serves a caller that hands over the folder of the OBJ. The engine hands over the file alone."""
    for image in bpy.data.images:
        try:
            with open(bpy.path.abspath(image.filepath), "rb") as file:
                if image.source != "FILE":      # a film, by its name: it can start behind the picture measured here
                    raise _unread(image.name)
                _measure(file, image.name)
        except OSError:
            if image.source != "FILE":          # _check_pictures passes over a film
                raise glb.Unreadable(f"these pictures of the model are missing or damaged: {image.name}",
                                     "model.missing-files", "export it as glb with its pictures inside") from None
            continue        # a missing file is reported with all the others


def _unread(name):
    return glb.Unreadable(f"the size of {name} could not be read: it is damaged or of a kind that is not opened here",
                          "picture.unreadable", "save it as PNG, JPEG or WebP")


def _measure(file, name):
    """The size of a picture. Refused are too many pixels, and a size that cannot be told without opening it.

    Only its first bytes are read, since memory is what this protects."""
    head = file.read(24)
    file.seek(0)
    if len(head) == 24 and head.startswith(b"\x89PNG") and head[12:16] == b"IHDR":
        size = struct.unpack(">II", head[16:])      # always here in a PNG, also in one that Pillow does not open
    else:
        try:
            if head[4:8] == b"ftyp":        # an AVIF or HEIC can read as a TGA too, which has no mark of its own
                raise ValueError
            with warnings.catch_warnings():         # this one would print a path of this machine before our own words
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(file, formats=MEASURED) as picture:
                    size = picture.size
        except Image.DecompressionBombError:        # Pillow has a limit of its own and does not tell the size
            size = None
        except (OSError, ValueError, RuntimeError, OverflowError):      # the last for a damaged PSD
            raise _unread(name) from None
    if size and size[0] * size[1] <= MOST_PICTURE:
        return size
    size = f"{size[0]} by {size[1]} pixels" if size else "far too many pixels"
    raise glb.Unreadable(f"{name} is too large to open safely: {size}", "picture.too-large",
                         "make this picture smaller first")


def dress(meshes, order, model, drawn, work, near):
    """Give the meshes of stage their materials and the numbers at their corners.

    Surfaces closer together than near, in units of stage, do not shade each other. Returns whether something is
    see-through."""
    materials, images, skins, see_through = {}, {}, [], False
    # places in the pictures of colour, metal, occlusion and glass
    spots = {"before": [], "shine": [], "shade": [], "glass": []}
    numbers = {"tint": [], "clear": [], "matter": []}

    @functools.cache
    def opened(number, values):
        """The picture of a texture, how it goes on past its edges and whether it stays sharp.

        Many materials and textures can share an image. It is opened once as colours and once as values, since Blender
        reads the same pixels differently for the two."""
        content, ways, sharp = model.picture(number)
        source = glb._source(model.json["textures"][number]), values
        if source not in images:
            images[source] = unwrap._load(content, work)
            if values:
                images[source].colorspace_settings.name = "Non-Color"
        return images[source], ways, sharp

    def find(name, part, info):
        """The picture that info names, opened, if the part has the layout for it."""
        places = model.spots(part, info)
        spots[name].append((np.zeros((len(part.own), 2)) if places is None else places)[part.corners])
        return None if places is None else opened(info["index"], True)

    for part in model.parts:
        number, places, tint = model.colour(part)
        spots["before"].append((np.zeros((len(part.own), 2)) if places is None else places)[part.corners])
        matter, clear = model.matter(part), model.see_through(part.primitive)
        see_through |= clear
        tint = np.maximum(tint, 0)[part.corners]            # a value below zero could look like MARK
        solid = np.ones_like(tint[:, :, 3:])
        numbers["tint"].append(np.concatenate((tint[:, :, :3], solid), 2))
        # What passes as through glass rides beside the opacity: only the shade reads it, never the colour map.
        through = solid * np.clip(matter.passes, 0, 1)
        numbers["clear"].append(np.concatenate((np.repeat(tint[:, :, 3:] if clear else solid, 3, 2), through), 2))
        # A cutoff above 1 stays as it is: it cuts away even what is not see-through at all.
        values = [*np.clip([matter.rough, matter.metal, matter.strength], 0, 1), matter.cutoff or 0]
        numbers["matter"].append(np.tile(values, (len(part.corners), 3, 1)))
        shine, shade = find("shine", part, matter.shine), find("shade", part, matter.shade)
        glass, passes = find("glass", part, matter.glass), matter.passes > 0
        # Only what changes the nodes makes another material: thousands of plain ones would take minutes to prepare.
        kind = number, shine, shade, matter.glossy, clear, matter.cutoff is not None, passes, glass
        if kind not in materials:
            material = unwrap._material(None if number is None else opened(number, False), clear, work)
            metal = _add_values(material, shine, shade, matter.glossy)
            _add_shade(material, matter.cutoff is not None, near, passes, glass, metal)
            materials[kind] = len(materials), material
        skins.append(np.full(len(part.corners), materials[kind][0]))
    for name, rows in spots.items():
        rows = np.take_along_axis(np.concatenate(rows)[drawn], order[:, :, None], 1)
        rows = rows * (1, -1) + (0, 1)      # glTF counts from the top
        for mesh, own in meshes:
            unwrap._write(mesh.uv_layers.new(name=name).uv, "vector", rows[own])
    for name, rows in numbers.items():      # 8 bits would round a factor
        rows = np.take_along_axis(np.concatenate(rows)[drawn], order[:, :, None], 1)
        for mesh, own in meshes:
            unwrap._write(mesh.color_attributes.new(name, "FLOAT_COLOR", "CORNER").data, "color", rows[own])
    skins = np.concatenate(skins)[drawn].astype(np.int32)
    for mesh, own in meshes:
        for _, material in materials.values():
            mesh.materials.append(material)
        mesh.polygons.foreach_set("material_index", skins[own])
    return see_through


def _add_values(material, shine, shade, glossy):
    """One more way out of a material: its own occlusion in red, roughness in green and metallic in blue.

    Returns where the metallic comes out, since the shade needs it too."""
    tree = material.node_tree
    join = functools.partial(unwrap._join, tree)
    rough, metal, strength = join("ShaderNodeSeparateColor", join("ShaderNodeVertexColor", layer_name="matter")[0])
    if shine:
        colour, alpha = unwrap._look_up(join, *shine, "shine")
        _, green, blue = join("ShaderNodeSeparateColor", colour)
        rough = join("ShaderNodeMath", rough, alpha if glossy else green, operation="MULTIPLY")[0]
        metal = join("ShaderNodeMath", metal, blue, operation="MULTIPLY")[0]        # stays 0 when glossy
    if glossy:
        rough = join("ShaderNodeMath", 1.0, rough, operation="SUBTRACT")[0]
    own = 1.0
    if shade:
        red = join("ShaderNodeSeparateColor", unwrap._look_up(join, *shade, "shade")[0])[0]
        less = join("ShaderNodeMath", red, 1.0, operation="SUBTRACT")[0]
        own = join("ShaderNodeMath", strength, less, 1.0, operation="MULTIPLY_ADD")[0]
    glow = tree.nodes.new("ShaderNodeEmission")
    glow.name = "values"
    tree.links.new(join("ShaderNodeCombineColor", own, rough, metal)[0], glow.inputs["Color"])
    return metal


def _add_shade(material, cuts, near, glassy, glass, metal):
    """One more way out of a material, for the occlusion: a surface that lets the light through where it is clear.

    glassy says that light also passes as through glass, and glass is the picture for that or None. metal is what
    _add_values returns."""
    tree = material.node_tree
    join = functools.partial(unwrap._join, tree)
    # Factor, corner colour and picture together: what unwrap._material links into its node "clear" is read here too.
    alpha = tree.nodes["clear"].inputs["Color"].links[0].from_socket
    if cuts:
        cutoff = join("ShaderNodeVertexColor", layer_name="matter")[1]
        passes = join("ShaderNodeMath", alpha, cutoff, operation="LESS_THAN")[0]
    else:
        passes = join("ShaderNodeMath", 1.0, alpha, operation="SUBTRACT")[0]
    if glassy:      # of the light that meets the surface, this share goes through it
        share = join("ShaderNodeVertexColor", layer_name="clear")[1]
        if glass:
            red = join("ShaderNodeSeparateColor", unwrap._look_up(join, *glass, "glass")[0])[0]
            share = join("ShaderNodeMath", share, red, operation="MULTIPLY")[0]
        other = join("ShaderNodeMath", 1.0, metal, operation="SUBTRACT")[0]     # the format: metal is never glass
        share = join("ShaderNodeMath", share, other, operation="MULTIPLY")[0]
        meets = join("ShaderNodeMath", 1.0, passes, operation="SUBTRACT")[0]
        passes = join("ShaderNodeMath", share, meets, passes, operation="MULTIPLY_ADD")[0]
    # How far the start of the ray lies from this surface, straight up from it: a slanted ray is longer than that.
    # Cycles turns the true normal towards the ray, so the product is never below zero.
    shape, path = tree.nodes.new("ShaderNodeNewGeometry"), tree.nodes.new("ShaderNodeLightPath")
    slant = join("ShaderNodeVectorMath", shape.outputs["Incoming"], shape.outputs["True Normal"],
                 operation="DOT_PRODUCT")[0]
    away = join("ShaderNodeMath", path.outputs["Ray Length"], slant, operation="MULTIPLY")[0]
    close = join("ShaderNodeMath", away, max(near, SAME), operation="LESS_THAN")[0]
    passes = join("ShaderNodeMath", passes, close, operation="MAXIMUM")[0]
    # Only for the rays: Blender multiplies the occlusion by how solid the surface is that is being baked.
    passes = join("ShaderNodeMath", path.outputs["Is Shadow Ray"], passes, operation="MULTIPLY")[0]
    mix = tree.nodes.new("ShaderNodeMixShader")
    mix.name = "shade"
    solid, empty = join("ShaderNodeBsdfDiffuse")[0], join("ShaderNodeBsdfTransparent")[0]
    for slot, source in zip(mix.inputs, (passes, solid, empty)):
        tree.links.new(source, slot)


def _target(material, picture):
    """Tell a material which picture to draw on: that of its node which is active and selected."""
    nodes = material.node_tree.nodes
    node = nodes.get("target") or nodes.new("ShaderNodeTexImage")
    node.name, node.image, node.select = "target", picture, True
    nodes.active = node


def draw(thing, way, size, samples, must, kind="EMIT"):
    """The light that comes out this way, rows from the top. MARK stays where nothing was drawn.

    With the kind AO it is the share of the rays from each pixel that find nothing within the reach.

    must says which pixels have to be drawn, or the bake has failed."""
    picture = bpy.data.images.new("picture", size, size, float_buffer=True)
    picture.colorspace_settings.name = "Non-Color"
    picture.pixels.foreach_set(np.full(size * size * 4, MARK, np.float32))
    for material in thing.data.materials:
        tree = material.node_tree
        tree.links.new(tree.nodes[way].outputs[0], tree.nodes["exit"].inputs["Surface"])
        _target(material, picture)
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    cycles = scene.cycles
    cycles.device, cycles.samples, cycles.seed = "CPU", samples, 0
    cycles.use_adaptive_sampling = cycles.use_denoising = False
    cycles.transparent_max_bounces = 64         # after so many clear layers a ray counts as stopped, as in a render
    unwrap._only(thing)
    # Blender's own margin would hide a material that was left out under the colours of its neighbours.
    bpy.ops.object.bake(type=kind, uv_layer=unwrap.LAYOUT, margin=0, use_clear=False,
                        use_selected_to_active=False, target="IMAGE_TEXTURES", save_mode="INTERNAL")
    rows = np.empty(size * size * 4, np.float32)
    picture.pixels.foreach_get(rows)
    bpy.data.images.remove(picture)
    drawn = rows.reshape(size, size, 4)[::-1, :, :3].copy()
    # Blender says that all went well even when it left out a material. One that lies wholly under another in a layout
    # kept on request is not noticed. That is accepted: its pixels still hold the value of one of their surfaces, and
    # more is not promised there.
    lost = int((must & (drawn[:, :, 0] == MARK)).sum())
    if lost:
        raise RuntimeError(f"{lost} of {int(must.sum())} pixels were not drawn")
    return drawn


def grow(drawn, rings):
    """Carry the values past the edges of the pieces, one ring of pixels after the other. Changes drawn itself."""
    size, wide = len(drawn), len(drawn) + 2         # one more pixel on each side, so that each has eight neighbours
    there = np.pad(drawn[:, :, 0] != MARK, 1)
    near = there[:-2] | there[1:-1] | there[2:]
    near = near[:, :-2] | near[:, 1:-1] | near[:, 2:]
    y, x = np.nonzero(near & ~there[1:-1, 1:-1])
    ring, there = (y + 1) * wide + x + 1, there.ravel()
    steps = np.array([down * wide + right for down in (-1, 0, 1) for right in (-1, 0, 1) if down or right])
    for _ in range(rings):          # only the pixels of the ring are looked at: a map can have 16 million
        if not len(ring):
            break
        beside = ring[:, None] + steps
        known = there[beside]
        y, x = np.divmod(beside, wide)
        values = drawn[(y - 1).clip(0, size - 1), (x - 1).clip(0, size - 1)] * known[:, :, None]
        drawn[ring // wide - 1, ring % wide - 1] = values.sum(1) / known.sum(1)[:, None]
        there[ring] = True
        y, x = np.divmod(np.unique(beside[~there[beside]]), wide)
        inside = (y > 0) & (y <= size) & (x > 0) & (x <= size)
        ring = (y * wide + x)[inside]
    return drawn


def fill(drawn, neutral=None):
    """Put the neutral value, or the average of all that was drawn, where nothing was drawn. Changes drawn itself."""
    empty = drawn[:, :, 0] == MARK
    drawn[empty] = np.rint(drawn[~empty].mean(0, dtype=np.float64)) if neutral is None else neutral
    return drawn


def maps(thing, size, margin, must, clear, rays, reach):
    """The finished maps by name, 8 bits a value. The rays of the occlusion go as far as reach, in units of stage."""
    colour = _bytes(grow(draw(thing, "colour", size, FEW, must), margin), light=True)
    if clear:
        opacity = _bytes(grow(draw(thing, "clear", size, FEW, must), margin))
        colour = np.concatenate((colour, opacity[:, :, :1]), 2)
    values = draw(thing, "values", size, FEW, must)
    scene = bpy.context.scene
    scene.world = bpy.data.worlds.new("world")          # it holds the reach, and an empty file has none
    scene.world.light_settings.distance = reach
    shade = draw(thing, "shade", size, rays, must, "AO")[:, :, 0]
    # The darker one: a picture of the file mostly holds the same shade already, and twice would be too dark.
    np.minimum(values[:, :, 0], shade, out=values[:, :, 0])
    values = _bytes(grow(values, margin))
    done = {"base_color": fill(colour), "occlusion": fill(values[:, :, :1], 255)[:, :, 0]}
    values = fill(values[:, :, 1:])
    done.update(roughness=values[:, :, 0], metallic=values[:, :, 1])
    return {name: rows.astype(np.uint8) for name, rows in done.items()}


def _bytes(drawn, light=False):
    """Values from 0 to 255, still with MARK where nothing was drawn. Light is stored as pictures store colours."""
    rows = drawn.clip(0, 1)
    if light:
        rows = np.where(rows <= 0.0031308, rows * 12.92, 1.055 * rows ** (1 / 2.4) - 0.055)
    # 0.1 is 25.5 of 255. Blender hands it back a hair too small in places, and the map may not be speckled for that.
    return np.where(drawn == MARK, np.float32(MARK), np.floor(rows * 255 + 0.501))
