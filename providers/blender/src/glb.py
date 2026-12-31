"""Read a glTF or GLB file, give its triangles new texture coordinates and pictures, and leave all else as it is."""
import base64
import collections
import copy
import json
import os
import re
import struct
import sys
from urllib.parse import unquote_to_bytes

import numpy as np

KINDS = {5120: "<i1", 5121: "<u1", 5122: "<i2", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
WIDTHS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}
TRIANGLES, STRIP, FAN = 4, 5, 6
PACKED = ("KHR_draco_mesh_compression", "EXT_meshopt_compression", "KHR_meshopt_compression")
# Extensions in which every number that points to a picture or to data is found below. Others may hold more of them.
KNOWN = ("EXT_texture_webp", "EXT_texture_avif", "EXT_mesh_gpu_instancing")
VARIANTS, OLD_KIND = "KHR_materials_variants", "KHR_materials_pbrSpecularGlossiness"
GLASS = "KHR_materials_transmission"

# What a material says about its surface besides its colour. With glossy, the old kind of material, rough and shine tell
# how glossy it is instead. shine and shade point to pictures or are None, cutoff is None unless it cuts holes.
# passes is the share of the light that goes through it as through glass, and glass a picture for that or None.
Matter = collections.namedtuple("Matter", "rough metal strength shine shade glossy cutoff passes glass")


class Unreadable(ValueError):
    """Say what is wrong with the file, and which kind of problem it is."""

    def __init__(self, message, code="model.unreadable", fix="export it again, best as glb"):
        super().__init__(message)
        self.code, self.fix = code, fix


class Part:
    """The triangles of one primitive: the points they use, the point at each corner, and where the first copy of the part stands.

    mesh is the number of the mesh that the part belongs to. Many parts can share one long list of points, so each
    remembers only which ones are its own."""

    def __init__(self, primitive, corners, points, place, mesh):
        self.primitive, self.place, self.mesh = primitive, place, mesh
        self.own, corners = np.unique(corners, return_inverse=True)
        self.corners, self.points = corners.reshape(-1, 3), points[self.own]


class Model:
    def __init__(self, path):
        with open(path, "rb") as f:
            data = f.read()
        block = None
        if data[:4] == b"glTF":
            if len(data) < 20 or len(data) < struct.unpack_from("<I", data, 8)[0]:
                raise Unreadable("this GLB file is damaged or was cut short", fix="download or export it again")
            length = struct.unpack_from("<I", data, 12)[0]
            rest = data[20 + length:]
            block = rest[8:8 + struct.unpack_from("<I", rest)[0]] if len(rest) >= 8 and rest[4:8] == b"BIN\0" else None
            data = data[20:20 + length]
        self.json = json.loads(data)
        if not isinstance(self.json, dict):
            raise Unreadable("this file does not describe a model")
        if any(name in self.json.get("extensionsUsed", []) for name in PACKED):
            raise Unreadable("this model is packed with mesh compression, which cannot be opened here", "model.compressed",
                             "export it again without mesh compression")
        self.buffers = [block if "uri" not in buffer else self._inside(buffer["uri"]) for buffer in self.json.get("buffers", [])]
        for buffer, content in zip(self.json.get("buffers", []), self.buffers):
            if content is None or len(content) < buffer["byteLength"]:
                raise Unreadable("a part of the data of this model is missing", fix="download or export it again")
        for image in self.json.get("images", []):
            if "uri" in image:
                self._inside(image["uri"])
        self.parts = self._parts()

    def _inside(self, uri):
        found = re.match(r"data:[^,]*?(;base64)?,", uri)
        if not found:
            raise Unreadable(f"the model needs {uri[:80]}, a file next to it", "model.missing-files", "export it as glb, which holds everything inside")
        content = uri[found.end():]
        return base64.b64decode(unquote_to_bytes(content)) if found[1] else unquote_to_bytes(content)

    def _view(self, number):
        view = self.json["bufferViews"][number]
        start = view.get("byteOffset", 0)
        content = self.buffers[view["buffer"]][start:start + view["byteLength"]]
        if len(content) < view["byteLength"]:
            raise Unreadable("a part of the data of this model is missing", fix="download or export it again")
        return content

    def raw(self, number):
        """The values of an accessor as they are stored, one row for each element."""
        accessor = self.json["accessors"][number]
        kind, width = np.dtype(KINDS[accessor["componentType"]]), WIDTHS[accessor["type"]]
        rows = self._rows(accessor, _whole(accessor["count"]), kind, width)
        if "sparse" in accessor:
            sparse = accessor["sparse"]
            count, rows = _whole(sparse["count"]), rows.copy()
            where = self._rows(sparse["indices"], count, np.dtype(KINDS[sparse["indices"]["componentType"]]), 1).ravel()
            if ((where < 0) | (where >= len(rows))).any():      # below zero would count from the end without a word
                raise Unreadable("a list in this model is shorter than it says", fix="download or export it again")
            rows[where] = self._rows(sparse["values"], count, kind, width)
        return rows

    def _rows(self, source, count, kind, width):
        if "bufferView" not in source:
            return np.zeros((count, width), kind)
        size = kind.itemsize * width
        step = self.json["bufferViews"][source["bufferView"]].get("byteStride", size)
        content = np.frombuffer(self._view(source["bufferView"]), np.uint8, offset=source.get("byteOffset", 0))
        if count and len(content) < step * (count - 1) + size:
            raise Unreadable("a list in this model is shorter than it says", fix="download or export it again")
        rows = np.lib.stride_tricks.as_strided(content, (count, size), (step, 1), writeable=False)
        return np.ascontiguousarray(rows).view(kind).reshape(count, width)

    def values(self, number):
        rows, accessor = self.raw(number), self.json["accessors"][number]
        if not accessor.get("normalized") or rows.dtype.kind == "f":
            return rows.astype(np.float64)
        return np.maximum(rows / np.iinfo(rows.dtype).max, -1.0)

    def _places(self):
        """Where the first copy of each mesh stands. One that bones place has no place of its own."""
        first = {mesh: copies[0] for mesh, copies in self.stands().items()}
        return {mesh: np.eye(4) if held else place for mesh, (place, held) in first.items()}

    def stands(self, shown=False):
        """For each mesh every node that shows the mesh: where the node stands, and whether bones place it instead.

        With shown, only the nodes in the scene that the file opens with."""
        nodes, scenes, copies = self.json.get("nodes", []), self.json.get("scenes"), {}
        below = {child for node in nodes for child in node.get("children", [])}
        # A file without scenes does not say what to show, so everything counts.
        opened = set(scenes[self.json.get("scene", 0)].get("nodes", []) if shown and scenes else range(len(nodes)))
        waiting = [(number, np.eye(4), False) for number in range(len(nodes)) if number not in below][::-1]
        seen = set()
        while waiting:
            number, place, inside = waiting.pop()
            if number in seen:
                raise Unreadable("the parts of this model are fastened to each other in a circle")
            seen.add(number)
            node = nodes[number]
            place, inside = place @ _matrix(node), inside or number in opened
            if "mesh" in node and inside:
                copies.setdefault(node["mesh"], []).append((place, "skin" in node))
            waiting += [(child, place, inside) for child in reversed(node.get("children", []))]
        return copies

    def _parts(self):
        places, parts = self._places(), []
        for number, mesh in enumerate(self.json.get("meshes", [])):
            for primitive in mesh["primitives"]:
                if primitive.get("mode", TRIANGLES) not in (TRIANGLES, STRIP, FAN) or "POSITION" not in primitive["attributes"]:
                    continue
                points = self.values(primitive["attributes"]["POSITION"])
                order = self.raw(primitive["indices"]).ravel().astype(np.int64) if "indices" in primitive else np.arange(len(points))
                corners = _triangles(order, primitive.get("mode", TRIANGLES))
                # below zero would count from the end without a word
                if len(corners) and (corners.min() < 0 or corners.max() >= len(points)):
                    raise Unreadable("some surfaces of this model use corners that are not in the file", fix="download or export it again")
                if len(corners):
                    parts.append(Part(primitive, corners, points, places.get(number, np.eye(4)), number))
                    if not np.isfinite(parts[-1].points).all():
                        raise Unreadable("some corners of this model have no place")
        return parts

    def colour(self, part):
        """How this part gets its colour now: its picture or None, places in the picture, and a tint for each point."""
        primitive = part.primitive
        material = self._material(primitive)
        holder, picture, factor = _slot(material)
        tint = np.tile(np.array(_factor(holder, factor, [1, 1, 1, 1], 4), np.float64), (len(part.own), 1))
        if "COLOR_0" in primitive["attributes"]:
            own = self.values(primitive["attributes"]["COLOR_0"])[part.own]
            if not np.isfinite(own).all():
                raise Unreadable("some corners of this model have a broken colour, which should be finite numbers")
            tint[:, :own.shape[1]] *= own
        info = holder.get(picture)
        spots = self.spots(part, info)
        return (None, None, tint) if spots is None else (info["index"], spots, tint)

    def spots(self, part, info):
        """The places of the part's points in the picture of info, or None when the part has no such layout.

        An empty info asks for the first layout itself, which no picture has to be read from."""
        number = None if info is None else part.primitive["attributes"].get(f"TEXCOORD_{_layer(info)}")
        if number is None:
            return None
        turn = info.get("extensions", {}).get("KHR_texture_transform", {})
        angle, spots = turn.get("rotation", 0), self.values(number)[part.own, :2]
        sound = np.isfinite(spots).all()
        if sound:       # numpy warns of a product with infinity, and prints a path of this machine
            with np.errstate(over="ignore", invalid="ignore"):      # the transform may hold one, or lead to one
                spots = spots * turn.get("scale", [1, 1])
                spots = spots @ np.array([[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]])
                spots = spots + turn.get("offset", [0, 0])
            sound = np.isfinite(spots).all()
        if info and not sound:      # they would be drawn black, or in a mix of colours
            raise Unreadable("some corners of this model have a broken place in a picture, "
                             "which should be finite numbers")
        return spots

    def normals(self, part):
        """The direction that the surface faces at each point of the part, or None when the file does not say."""
        number = part.primitive["attributes"].get("NORMAL")
        return None if number is None else self.values(number)[part.own]

    def matter(self, part):
        """What the material of this part says besides its colour, or what the format says where it is silent."""
        material = self._material(part.primitive)
        holder, shade = _slot(material)[0], material.get("occlusionTexture")
        glossy = material.get("extensions", {}).get(OLD_KIND) is not None
        rough, shine = (("glossinessFactor", "specularGlossinessTexture") if glossy else
                        ("roughnessFactor", "metallicRoughnessTexture"))
        glass = material.get("extensions", {}).get(GLASS) or {}
        passes = _factor(glass, "transmissionFactor", 0)     # where nothing passes, its picture says nothing either
        strength = _factor(shade or {}, "strength", 1, whose=" of its occlusionTexture")
        return Matter(rough=_factor(holder, rough, 1), metal=0 if glossy else _factor(holder, "metallicFactor", 1),
                      strength=strength, shine=holder.get(shine), shade=shade, glossy=glossy,
                      cutoff=_factor(material, "alphaCutoff", 0.5) if material.get("alphaMode") == "MASK" else None,
                      passes=passes, glass=glass.get("transmissionTexture") if passes else None)

    def picture(self, number):
        """The file of a texture, how it goes on past its edges (across, down), and whether its pixels stay sharp."""
        texture = self.json["textures"][number]
        source = _source(texture)
        if source is None:
            raise Unreadable("the pictures of this model are packed for graphics cards, which cannot be opened here", "model.compressed",
                             "export it again with PNG or JPEG pictures")
        image = self.json["images"][source]
        sampler = self.json["samplers"][texture["sampler"]] if "sampler" in texture else {}
        content = self._inside(image["uri"]) if "uri" in image else self._view(image["bufferView"])
        return content, (sampler.get("wrapS", 10497), sampler.get("wrapT", 10497)), sampler.get("magFilter") == 9728

    def see_through(self, primitive):
        return self._material(primitive).get("alphaMode", "OPAQUE") != "OPAQUE"

    def _material(self, primitive):
        return self.json["materials"][primitive["material"]] if "material" in primitive else {}

    def vet(self):
        """Refuse a file naming a list, material or picture it lacks, before a layout is made and the writer trusts it.

        The writer adds lists and pictures behind those of the file. A number just past the last one would then point
        to something new without a word, and one further out would end as provider.failed. So every list that a part to
        be rewritten names is checked, also one that is then left out, and its rows have to fit its data. Of a list that
        only stays in the file, just the numbers are checked, since its rows may be of a kind that is not known here.
        Two things are left to the writer, which reads the lists: a layout or colour with too few rows for its part
        (see _pick), and a sparse row outside its list (see raw). This reads only sizes, so it costs little."""
        accessors = len(self.json.get("accessors", []))
        for part in self.parts:
            primitive = part.primitive
            top = int(part.own[-1])     # the part's highest point; a carried list needs a row for it
            named = list(primitive["attributes"].items())
            named += [("indices", primitive["indices"])] if "indices" in primitive else []
            named += [(name, number) for target in primitive.get("targets", []) for name, number in target.items()]
            for name, number in named:
                # a layout or colour is row-checked in _pick where it is used; each path carries its own
                carried = name != "indices" and not re.fullmatch(r"(TEXCOORD|COLOR)_\d+", name)
                self._names_list(number, accessors, top if carried else None)
        for number in _accessors(self.json) if self.parts else ():      # also points, bones, movements and copies
            if number is not None:
                self._names_kept_list(number, accessors)
        materials = len(self.json.get("materials", []))
        for mesh in self.json["meshes"] if self.parts else ():      # also points and lines, whose material stays
            for primitive in mesh["primitives"]:
                self._names_materials(primitive, materials)
        pictures, images, samplers = (len(self.json.get(name, [])) for name in ("textures", "images", "samplers"))
        # the writer tidies the pictures only when every extension is known, and then it follows every number
        whole = all(_known(name) for name in self.json.get("extensionsUsed", []))
        if not whole:       # every picture stays in the file, also one that only an unknown extension uses
            for number in range(images):
                self._names_image(number, images)
        # every picture a material names; a null is no picture
        for info in _infos(_understood(self.json.get("materials", []), whole)):
            self._names_picture(info["index"], pictures, images, samplers, whole)
        for name, extension in (self.json.get("extensions") or {}).items():     # and a picture an extension names
            if _known(name):        # the writer tidies only extensions it knows, and leaves the rest untouched
                extension = _understood(extension, whole)
                for info in _infos(extension):
                    self._names_picture(info["index"], pictures, images, samplers, whole)
                for holder in _holders(extension, "source"):        # a source the extension holds of its own
                    self._names_image(holder["source"], images)

    def vet_moving(self, baked=False):
        """Refuse a broken texCoord that a new layout makes the writer read, before anything is drawn.

        It takes the steps of _dress on copies, so that nothing is refused here that the writer would take."""
        look, chosen = len(self.json.get("textures", [])), set()
        for primitive in (part.primitive for part in self.parts):
            choices = ((primitive.get("extensions") or {}).get(VARIANTS) or {}).get("mappings") or []
            numbers = {primitive.get("material"), *(choice["material"] for choice in choices)} - {None}
            chosen |= {(number, number == primitive.get("material")) for number in numbers}
        for number, shown in chosen:
            material = copy.deepcopy(self.json["materials"][number])
            if shown:
                _paint(material, look, look + 1 if baked else None)
            for info in _moving(material, look):
                _layer(info)

    def _names_list(self, number, count, top=None):
        """A number names a list the file has; one every path carries also has a row for each of its points."""
        if not _is_index(number, count):
            raise Unreadable("this model points to a list of numbers that is not in it")
        self._fits(self.json["accessors"][number], top)

    def _names_kept_list(self, number, count):
        """A list that stays as it is: its number and those of its data are in the file, whatever its rows hold."""
        number = _whole(number)
        if not _is_index(number, count):
            raise Unreadable("this model points to a list of numbers that is not in it")
        accessor = self.json["accessors"][number]
        sparse = accessor.get("sparse") or {}
        for source in (accessor, sparse.get("indices") or {}, sparse.get("values") or {}):
            if source.get("bufferView") is not None:
                self._names_view(source["bufferView"])

    def _fits(self, accessor, top=None):
        """The rows of an accessor lie inside their buffer view, judged from the sizes alone so nothing is read."""
        for holder in (accessor, accessor["sparse"]) if "sparse" in accessor else (accessor,):
            if not _is_index(_whole(holder.get("count")), float("inf")):        # any whole number from zero up
                raise Unreadable("a part of the data of this model is missing", fix="download or export it again")
        kind, width = np.dtype(KINDS[accessor["componentType"]]), WIDTHS[accessor["type"]]
        if top is not None and accessor["count"] <= top:        # _pick reads the row at the part's highest point
            raise Unreadable("a list in this model is shorter than it says", fix="download or export it again")
        self._within(accessor, accessor["count"], kind, width)
        if "sparse" in accessor:
            sparse = accessor["sparse"]
            self._within(sparse["indices"], sparse["count"], np.dtype(KINDS[sparse["indices"]["componentType"]]), 1)
            self._within(sparse["values"], sparse["count"], kind, width)

    def _within(self, source, count, kind, width):
        if "bufferView" not in source:
            return
        view = self._names_view(source["bufferView"])
        size = kind.itemsize * width
        inside = view["byteLength"] - source.get("byteOffset", 0)
        if count and inside < view.get("byteStride", size) * (count - 1) + size:
            raise Unreadable("a list in this model is shorter than it says", fix="download or export it again")

    def _names_materials(self, primitive, count):
        """The material of a part and those of its variants are in the file. A part that names none is sound."""
        choices = ((primitive.get("extensions") or {}).get(VARIANTS) or {}).get("mappings") or []
        for holder in [primitive, *choices] if primitive.get("material") is not None else choices:
            number = _whole(holder.get("material"))
            if not _is_index(number, count):
                raise Unreadable("this model points to a material that is not in it")
            holder["material"] = number     # the writer looks the material up by it, which 1.0 cannot do

    def _names_view(self, number):
        """The buffer view of this number, which the file has and which lies inside its buffer."""
        views = self.json.get("bufferViews", [])
        if not _is_index(number, len(views)):
            raise Unreadable("a part of the data of this model is missing", fix="download or export it again")
        view = views[number]
        start = view.get("byteOffset", 0)
        buffer = view.get("buffer", -1)
        if not _is_index(buffer, len(self.buffers)) or len(self.buffers[buffer]) < start + view["byteLength"]:
            raise Unreadable("a part of the data of this model is missing", fix="download or export it again")
        return view

    def _names_image(self, number, images):
        """A number names an image the file has, and a buffer view that the image names is there as well."""
        if not _is_index(number, images):
            raise Unreadable("this model points to a picture that is not in it")
        view = self.json["images"][number].get("bufferView")
        if view is not None:
            self._names_view(view)

    def _names_picture(self, number, pictures, images, samplers, whole):
        """A number names a picture the file has, and so do its sources and sampler."""
        if not _is_index(number, pictures):
            raise Unreadable("this model points to a picture that is not in it")
        texture = self.json["textures"][number]
        source = _source(texture)
        if source is not None and not _is_index(source, images):        # a None source is packed for a card, read later
            raise Unreadable("this model points to a picture that is not in it")
        # A texture can name more than one image, such as a plain one beside a webp, and the writer renumbers them all.
        # What only an unknown extension names it leaves alone.
        for holder in _holders(_understood(texture, whole), "source"):
            self._names_image(holder["source"], images)
        if texture.get("sampler") is not None and not _is_index(texture["sampler"], samplers):
            raise Unreadable("this model points to a sampler that is not in it")

    def write(self, path, places, picture, packed=None, kept=False):
        """Save as GLB. places holds the new texture coordinates of the corners of each part, picture is a PNG file.

        packed is a PNG file as well: occlusion in red, roughness in green, metallic in blue. With it, the layouts of
        the file keep their numbers, since a viewer may read a light map or data of its own from one by its number.

        kept goes with packed and says that places are those of the file's own first layout, so nothing has to move, and
        what moves a layout still fits it."""
        model = self.json
        before = len(model.setdefault("bufferViews", []))
        model.setdefault("materials", []), model.setdefault("textures", []), model.setdefault("images", [])
        self.added = []
        look = len(model["textures"])
        sampler = {"magFilter": 9729, "minFilter": 9987, "wrapS": 33071, "wrapT": 33071}
        model.setdefault("samplers", []).append(sampler)
        for content in (picture,) if packed is None else (picture, packed):
            model["images"].append({"mimeType": "image/png", "bufferView": self._add(content)})
            model["textures"].append({"source": len(model["images"]) - 1, "sampler": len(model["samplers"]) - 1})
        layers, again = self._dress(look, None if packed is None else look + 1, kept)
        old = set()
        for part, spots in zip(self.parts, places):
            old.update(self._rewrite(part, spots, layers, again.get(id(part.primitive), ()), kept, packed is not None))
        # An unfamiliar extension may still refer to an original accessor by number.
        known = all(_known(name) for name in model.get("extensionsUsed", []))
        if known:
            used = set(_accessors(model))
            for number in old - used:       # nothing uses the old lists any more; an entry without data keeps the numbers of the others
                for key in ("bufferView", "byteOffset", "sparse"):
                    model["accessors"][number].pop(key, None)
            _drop_pictures(model)
        self._save(path, keep=0 if known else before)

    def _dress(self, look, pack=None, kept=False):
        """Put the new pictures into the materials: look has the colour, pack the packed values if there are any.

        Returns the new number of each old layout that is kept, and more numbers for the old first one (see _settle)."""
        model = self.json
        materials = model["materials"]
        own = [part.primitive for part in self.parts]
        first, plain = {id(primitive) for primitive in own}, None
        for primitive in own:
            if "material" not in primitive:
                if plain is None:
                    plain = len(materials)
                    materials.append({"pbrMetallicRoughness": {"metallicFactor": 0}})
                primitive["material"] = plain
        shown = {primitive["material"] for primitive in own}
        # The look that the file opens with is painted, also when it is chosen by its name.
        choices = [choice for primitive in own for choice in primitive.get("extensions", {}).get(VARIANTS, {}).get("mappings", [])
                   if choice["material"] != primitive["material"]]
        others = {primitive["material"] for mesh in model["meshes"] for primitive in mesh["primitives"]
                  if id(primitive) not in first and "material" in primitive}
        before = {number: copy.deepcopy(materials[number]) for number in shown | {choice["material"] for choice in choices}}
        for number in sorted(shown):
            _paint(materials[number], look, pack)
        moved = {number: _moving(materials[number], look) for number in shown}
        # A material that lines, points or another variant use as well needs a copy that still has its own colour.
        for primitive in (primitive for mesh in model["meshes"] for primitive in mesh["primitives"]):
            if id(primitive) not in first and primitive.get("material") in shown & others:
                primitive["material"] = self._copy(before, primitive["material"], "kept")
        for choice in choices:
            number = choice["material"]
            if number in shown | others:
                choice["material"] = self._copy(before, number, "variant")
                moved[choice["material"]] = _moving(materials[choice["material"]], look)
            else:
                moved[number] = _moving(materials[number], look)
        if pack is not None:
            return self._settle({} if kept else moved)      # what uses a kept first layout still finds it there
        layers = {old: new for new, old in enumerate(sorted({_layer(info) for infos in moved.values() for info in infos}), 1)}
        for info in (info for infos in moved.values() for info in infos):
            turn = info.get("extensions", {}).get("KHR_texture_transform", {})
            info["texCoord"] = layers[_layer(info)]
            turn.pop("texCoord", None)
        return layers, {}

    def _settle(self, moved):
        """Make room for the new first layout and leave all others under their numbers.

        moved holds what points to an old picture, for each material that has been looked at.
        Returns each number that stays, and for each primitive the numbers under which it gets its old first layout."""
        has, users = {}, {}         # the layouts of each primitive, and the primitives that use each material
        for primitive in (part.primitive for part in self.parts):
            found = (re.fullmatch(r"TEXCOORD_(\d+)", name) for name in primitive["attributes"])
            has[id(primitive)] = {int(layer[1]) for layer in found if layer}
            choices = primitive.get("extensions", {}).get(VARIANTS, {}).get("mappings", [])
            for material in {primitive["material"], *(choice["material"] for choice in choices)}:
                users.setdefault(material, []).append(id(primitive))
        needs = {key: set() for key in has}
        for material, infos in moved.items():
            for info in infos:      # a viewer that does not know the transform reads the number outside it
                info["texCoord"] = _layer(info)
            infos = [info for info in infos if _layer(info) == 0]
            if not infos:
                continue
            taken = set().union(*(has[key] for key in users[material]))
            free = min(set(range(1, len(taken) + 2)) - taken)
            for info in infos:
                info["texCoord"] = free
                info.get("extensions", {}).get("KHR_texture_transform", {}).pop("texCoord", None)
            for key in users[material]:
                needs[key].add(free)
        # A new number may leave no hole below it, so the old first layout goes there as well. A hole that the file had
        # above it stays: filled, it would look like a layout that the file never had.
        again = {key: sorted(set(range(1, max(needs[key]) + 1)) - has[key])
                 for key in has if needs[key] and 0 in has[key]}
        return {number: number for numbers in has.values() for number in numbers if number}, again

    def _copy(self, before, number, kind):
        copies = self.__dict__.setdefault("copies", {})
        if (number, kind) not in copies:
            self.json["materials"].append(copy.deepcopy(before[number]))
            copies[number, kind] = len(self.json["materials"]) - 1
        return copies[number, kind]

    def _rewrite(self, part, spots, layers, again, kept=False, baked=False):
        """Give one primitive its new places. A point on a cut gets one copy for each side.

        layers holds the new number of each old layout that is kept, again more numbers for the old first one. In a bake
        (baked) a shape key's layouts follow the part's, and corner colours past the first stay; the unwrap leaves
        both out."""
        primitive, corners, spots = part.primitive, part.own[part.corners.ravel()], spots.reshape(-1, 2).astype("<f4")
        rows = np.empty(len(corners), [("point", "<i8"), ("spot", "<i8")])
        rows["point"], rows["spot"] = corners, spots.view("<i8").ravel()
        _, first, order = np.unique(rows, return_index=True, return_inverse=True)
        points = corners[first]

        def carry(name):        # the new name of a carried list, or None to leave it out; the first layout is set apart
            layer = re.fullmatch(r"TEXCOORD_(\d+)", name)
            if layer:
                return f"TEXCOORD_{layers[int(layer[1])]}" if int(layer[1]) in layers else None
            if name.startswith("COLOR_"):       # COLOR_0 is in the picture now; a bake keeps the rest, the unwrap none
                return name if baked and name != "COLOR_0" else None
            return name

        def key(name):          # the same for a shape key, whose first layout rides the kept layout or the moved copies
            if not baked:
                return None if name.startswith(("TEXCOORD_", "COLOR_")) else name
            return ("TEXCOORD_0" if kept else None) if name == "TEXCOORD_0" else carry(name)

        old = list(primitive["attributes"].values()) + ([primitive["indices"]] if "indices" in primitive else [])
        attributes = {out: self._pick(number, points) for name, number in primitive["attributes"].items()
                      if (out := carry(name))}
        if again:       # one list can stand under many numbers
            attributes.update(dict.fromkeys((f"TEXCOORD_{number}" for number in again),
                                            self._pick(primitive["attributes"]["TEXCOORD_0"], points)))
        # A bake keeps COLOR_1 up; glTF wants numbers from 0, so a white COLOR_0 (it tints no pixel) fills the gap.
        if any(name.startswith("COLOR_") for name in attributes):
            attributes["COLOR_0"] = self._list(np.full((len(points), 4), 255, np.uint8),
                                               {"componentType": 5121, "type": "VEC4", "normalized": True})
        attributes["TEXCOORD_0"] = self._list(spots[first], {"componentType": 5126, "type": "VEC2"})
        primitive["attributes"] = attributes
        for target in primitive.get("targets", []):
            old += target.values()
            moves = {out: self._pick(number, points) for name, number in target.items() if (out := key(name))}
            if baked and again and "TEXCOORD_0" in target:
                moves.update(dict.fromkeys((f"TEXCOORD_{number}" for number in again),
                                           self._pick(target["TEXCOORD_0"], points)))
            if not moves:       # an empty shape key is not allowed, and without it the weights would not fit
                moves["POSITION"] = self._list(np.zeros((len(points), 3), "<f4"),
                                               {"componentType": 5126, "type": "VEC3"}, limits=True)
            target.clear()
            target.update(moves)
        wide = len(points) > 65535
        primitive["indices"] = self._list(order.ravel().astype("<u4" if wide else "<u2")[:, None],
                                          {"componentType": 5125 if wide else 5123, "type": "SCALAR"}, 34963)
        primitive.pop("mode", None)
        return old

    def _pick(self, number, points):
        accessor = self.json["accessors"][number]
        kept = {key: value for key, value in accessor.items() if key not in ("bufferView", "byteOffset", "sparse", "count", "min", "max")}
        rows = self.raw(number)
        if len(points) and points.max() >= len(rows):       # a carried layout or colour has no row for this point
            raise Unreadable("a list in this model is shorter than it says", fix="download or export it again")
        return self._list(rows[points], kept, limits="min" in accessor)

    def _list(self, rows, accessor, target=34962, limits=False):
        if limits:
            accessor = {**accessor, "min": rows.min(0).tolist(), "max": rows.max(0).tolist()}
        size, content, view = rows.dtype.itemsize * rows.shape[1], rows, {"target": target}
        if target == 34962 and size % 4:        # each element starts at a multiple of four
            content = np.zeros((len(rows), size + -size % 4), np.uint8)
            content[:, :size] = np.ascontiguousarray(rows).view(np.uint8).reshape(len(rows), size)
            view["byteStride"] = content.shape[1]
        elif target == 34962:
            view["byteStride"] = size
        self.json["accessors"].append({"bufferView": self._add(content.tobytes(), **view), "count": len(rows), **accessor})
        return len(self.json["accessors"]) - 1

    def _add(self, content, **more):
        self.json["bufferViews"].append({"buffer": -1 - len(self.added), "byteLength": len(content), **more})
        self.added.append(content)
        return len(self.json["bufferViews"]) - 1

    def _save(self, path, keep):
        """Only data that something in the file still points to is written, and the first lists if they have to keep their numbers."""
        model, chunks, size, numbers, views = self.json, [], 0, {}, []
        for holder in [{"bufferView": number} for number in range(keep)] + list(_holders(model, "bufferView")):
            number = holder["bufferView"]
            if number not in numbers:
                view = dict(model["bufferViews"][number])
                content = self.added[-1 - view["buffer"]] if view["buffer"] < 0 else self._view(number)
                view.update(buffer=0, byteOffset=size, byteLength=len(content))
                numbers[number] = len(views)
                views.append(view)
                chunks.append(content + b"\0" * (-len(content) % 4))
                size += len(chunks[-1])
            holder["bufferView"] = numbers[number]
        model["bufferViews"], model["buffers"] = views, [{"byteLength": size}]
        text = json.dumps(model, separators=(",", ":"), ensure_ascii=False).encode()
        text += b" " * (-len(text) % 4)
        with open(path, "wb") as f:
            f.write(struct.pack("<4s4I", b"glTF", 2, 28 + len(text) + size, len(text), 0x4E4F534A) + text)
            f.write(struct.pack("<I4s", size, b"BIN\0"))
            f.writelines(chunks)


def is_gltf(path):
    return os.path.splitext(path)[1].lower() in (".glb", ".gltf")


def _matrix(node):
    if "matrix" in node:
        return np.array(node["matrix"], np.float64).reshape(4, 4).T
    x, y, z, w = node.get("rotation", [0, 0, 0, 1])
    turn = np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])
    place = np.eye(4)
    place[:3, :3], place[:3, 3] = turn * node.get("scale", [1, 1, 1]), node.get("translation", [0, 0, 0])
    return place


def _triangles(order, mode):
    if mode == TRIANGLES:
        return order[:len(order) // 3 * 3].reshape(-1, 3)
    if len(order) < 3:
        return np.zeros((0, 3), np.int64)
    if mode == FAN:
        return np.c_[order[1:-1], order[2:], np.full(len(order) - 2, order[0])]
    corners = np.c_[order[:-2], order[1:-1], order[2:]]
    corners[1::2] = corners[1::2][:, [1, 0, 2]]
    a, b, c = corners.T
    return corners[(a != b) & (b != c) & (a != c)]       # strips jump with triangles that have no surface


def _slots(material):
    """Each place where a material holds its colour: the object, the name of the picture and of the plain colour."""
    old = material.get("extensions", {}).get(OLD_KIND)
    if old is not None:
        yield old, "diffuseTexture", "diffuseFactor"
    yield material.setdefault("pbrMetallicRoughness", {}), "baseColorTexture", "baseColorFactor"


def _paint(material, look, pack=None):
    """Put the new pictures into a material by their numbers: look has the colour, pack the packed values if any."""
    for holder, picture, factor in _slots(material):
        holder[picture] = {"index": look}
        holder[factor] = [1, 1, 1, 1]
    if pack is not None:        # the picture holds the final values, so nothing may scale them again
        material["pbrMetallicRoughness"].update(
            metallicRoughnessTexture={"index": pack}, metallicFactor=1, roughnessFactor=1)
        material["occlusionTexture"] = {"index": pack, "strength": 1}


def _slot(material):
    return next(_slots(dict(material)))


def _factor(holder, name, silent, count=1, whose=""):
    """What a material says under this name, or silent when it says nothing: one number, or a list of count of them.

    whose tells in the refusal what the name belongs to, where the name alone does not.
    A file can hold NaN and infinity, which spoil the pixels around them too. A number outside the range that the format
    allows is not refused here, only held back where it is used."""
    value = holder.get(name, silent)
    numbers = [value] if count == 1 else value
    if not (isinstance(numbers, list) and len(numbers) == count
            and all(isinstance(number, (int, float)) and abs(number) <= sys.float_info.max for number in numbers)):
        raise Unreadable(f"a material of this model has a broken {name}{whose}, which should be "
                         + ("one finite number" if count == 1 else f"{count} finite numbers"))
    return value


def _is_index(value, count):
    """Whether value is a whole number, not a bool, that names one of count things."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < count


def _whole(value):
    """A number without a fraction as a whole number, since glTF lets a file write 6 as 6.0; all else as it is."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _known(name):
    """Whether the provider understands an extension by its name, so the writer tidies its pictures."""
    return name.startswith("KHR_") or name in KNOWN


def _understood(value, whole):
    """value without the extensions that the provider does not know, at any depth: their numbers may mean anything.

    With whole nothing is taken out, since the writer then follows every number."""
    if whole:
        return value
    if isinstance(value, list):
        return [_understood(inner, whole) for inner in value]
    if not isinstance(value, dict):
        return value
    kept = {key: inner for key, inner in value.items() if key != "extras"}      # nobody looks for a number in there
    if isinstance(kept.get("extensions"), dict):
        kept["extensions"] = {name: inner for name, inner in kept["extensions"].items() if _known(name)}
    return {key: _understood(inner, whole) for key, inner in kept.items()}


def _source(texture):
    """The image a texture reads: its webp or avif source if it names one, else its plain source."""
    return next((texture["extensions"][name]["source"] for name in ("EXT_texture_webp", "EXT_texture_avif")
                 if name in (texture.get("extensions") or {})), texture.get("source"))


def _infos(value):
    """Everything in a material that points to a texture, also in extensions. A null in place of a number does not."""
    found = []
    if isinstance(value, dict):
        for key, inner in value.items():
            if key.endswith("Texture") and isinstance(inner, dict) and "index" in inner:
                if inner["index"] is not None:
                    found.append(inner)
            elif key != "extras":
                found += _infos(inner)
    elif isinstance(value, list):
        for inner in value:
            found += _infos(inner)
    return found


def _moving(material, count):
    """What in a material names one of the count pictures of the file, also in an extension that is not known here.

    Read through a new layout, the picture would be wrong. An extension can use such a name for something else, so what
    holds any other number stays as it is."""
    return [info for info in _infos(material) if _is_index(_whole(info["index"]), count)]


def _layer(info):
    """The number of the layout that a picture is read from. One in its transform counts before the one beside it."""
    turn = info.get("extensions", {}).get("KHR_texture_transform", {})
    number = _whole(turn.get("texCoord", info.get("texCoord", 0)))
    if not _is_index(number, float("inf")):     # no part has such a layout: the picture would be lost without a word
        raise Unreadable("a picture of this model has a broken texCoord, which should be a whole number from 0 up")
    return number


def _holders(value, name):
    if isinstance(value, dict):
        if isinstance(value.get(name), int):
            yield value
        for key, inner in value.items():
            if key != "extras":
                yield from _holders(inner, name)
    elif isinstance(value, list):
        for inner in value:
            yield from _holders(inner, name)


def _accessors(model):
    for mesh in model["meshes"]:
        for primitive in mesh["primitives"]:
            yield from primitive["attributes"].values()
            yield from (number for target in primitive.get("targets", []) for number in target.values())
            yield primitive.get("indices")
    for skin in model.get("skins", []):
        yield skin.get("inverseBindMatrices")
    for movement in model.get("animations", []):
        for sampler in movement["samplers"]:
            yield from (sampler["input"], sampler["output"])
    for node in model.get("nodes", []):
        yield from (node.get("extensions") or {}).get("EXT_mesh_gpu_instancing", {}).get("attributes", {}).values()


def _drop_pictures(model):
    """Leave out the textures and images that no material uses any more."""
    infos = _infos(model["materials"]) + _infos(model.get("extensions", {}))
    for info, name, key in ((infos, "textures", "index"), (None, "images", "source")):
        holders = info if info is not None else list(_holders(model["textures"], "source")) + list(_holders(model.get("extensions", {}), "source"))
        used = sorted({holder[key] for holder in holders})
        for holder in holders:
            holder[key] = used.index(holder[key])
        model[name] = [model[name][number] for number in used]
