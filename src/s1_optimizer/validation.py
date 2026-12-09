from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, DecimalException, InvalidOperation
from pathlib import Path, PurePosixPath
import xml.etree.ElementTree as ET

from .archive import ThreeMFArchive
from .constants import MAX_STRUCTURED_MEMBER_BYTES, MAX_XML_MEMBER_BYTES
from .model_xml import parse_model_settings
from .errors import InspectorError, PlanError
from .plate_layout import _component_path
from .stream_geometry import model_skeleton, mesh_vertices


@dataclass(frozen=True, slots=True)
class AssignmentValidation:
    filament_slots: int
    model_settings_members: tuple[str, ...]
    assignments_checked: int
    assignments_used: tuple[int, ...]
    warnings: tuple[str, ...]
    blockers: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def audit_variable_heights(
    raw: bytes,
    minimum: Decimal | None,
    maximum: Decimal | None,
    object_extents: dict[int, tuple[Decimal, ...]] | None = None,
):
    """Inspect BBS object_id=N|z;height;... profiles without altering them."""
    warnings, blockers, seen = [], [], set()
    try:
        lines = raw.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return [], ["Variable-layer profile is not UTF-8 text"]
    for number, line in enumerate(lines, 1):
        try:
            header, values = line.split("|")
            key, identity = header.split("=")
            object_id = int(identity)
            if key != "object_id" or object_id < 1 or object_id in seen:
                raise ValueError("invalid or duplicate object id")
            seen.add(object_id)
            profile = [Decimal(value) for value in values.split(";")]
            if len(profile) <= 4 or len(profile) % 2 or not all(v.is_finite() for v in profile):
                raise ValueError("expected at least three finite z/height pairs")
            positions, heights = profile[::2], profile[1::2]
            if any(z < 0 for z in positions) or any(a > b for a, b in zip(positions, positions[1:])):
                raise ValueError("z positions must be nonnegative and nondecreasing")
            if min(heights) <= 0:
                raise ValueError("layer heights must be positive")
            lower, upper = min(heights), max(heights)
            detail = f"Variable-layer object {object_id}: {len(heights)} points, heights {lower}..{upper} mm"
            if ((minimum is not None and lower < minimum)
                    or (maximum is not None and upper > maximum)):
                blockers.append(detail + "; outside selected machine bounds; profile was not flattened or clamped")
            else:
                warnings.append(detail + "; retained unchanged, review in Preview")
            if object_extents is not None:
                extents = object_extents.get(object_id, ())
                if not extents:
                    blockers.append(
                        detail + "; object id has no matching built model object in the 3MF"
                    )
                elif len(extents) != 1:
                    blockers.append(
                        detail + "; model object has instances with ambiguous Z extents"
                    )
                else:
                    endpoint, extent = positions[-1], extents[0]
                    tolerance = Decimal("0.001")
                    if endpoint > extent + tolerance:
                        blockers.append(
                            detail + f"; profile endpoint {endpoint} mm exceeds mesh Z extent "
                            f"{extent} mm"
                        )
                    else:
                        allowed_gap = maximum if maximum is not None else upper
                        gap = extent - endpoint
                        if gap > allowed_gap + tolerance:
                            warnings.append(
                                detail + f"; profile endpoint {endpoint} mm ends {gap} mm "
                                "below the mesh Z extent; retained for native Preview review"
                            )
                        else:
                            warnings.append(
                                detail + f"; object linkage and mesh Z extent {extent} mm verified"
                            )
        except (ValueError, InvalidOperation) as error:
            blockers.append(f"Invalid variable-layer profile at line {number}: {error}")
    return warnings, blockers


def _mesh_extents_by_object_id(archive: ThreeMFArchive) -> dict[int, tuple[Decimal, ...]]:
    """Resolve BBS's one-based scene-object indexes, not package resource IDs.

    Reviewed bbs_3mf.cpp imports profiles with model_object_index + 1; new
    scene objects are created on the first build reference to each resource.
    Follow scoped component links and measure streamed vertices after affine
    transforms. Never retain a mesh tree or flatten/rewrite adaptive profiles.
    """
    units = {"micron": Decimal("0.001"), "millimeter": Decimal(1),
             "centimeter": Decimal(10), "inch": Decimal("25.4"),
             "foot": Decimal("304.8"), "meter": Decimal(1000)}
    models = {}
    cache = {}

    def identity(value):
        try:
            result = int(value)
        except (ValueError, TypeError) as exc:
            raise PlanError("Invalid resource object ID in variable-layer audit") from exc
        if result < 1:
            raise PlanError("Invalid resource object ID in variable-layer audit")
        return result

    def load(path):
        if path not in models:
            with archive.open_member(path, max_bytes=MAX_XML_MEMBER_BYTES) as stream:
                root = ET.fromstring(model_skeleton(stream))
            unit = root.get("unit", "millimeter")
            if unit not in units:
                raise PlanError("Unsupported model units in variable-layer audit")
            resources = root.find("{*}resources")
            objects = {}
            for obj in resources.findall("{*}object") if resources is not None else ():
                object_id = identity(obj.get("id"))
                if object_id in objects:
                    raise PlanError("Duplicate resource object ID in variable-layer audit")
                objects[object_id] = obj
            models[path] = root, objects, unit
        return models[path]

    def matrix(value):
        if value is None:
            value = "1 0 0 0 1 0 0 0 1 0 0 0"
        try:
            result = tuple(Decimal(v) for v in value.split())
        except (ValueError, InvalidOperation) as exc:
            raise PlanError("Invalid transform in variable-layer audit") from exc
        if len(result) != 12 or not all(v.is_finite() for v in result):
            raise PlanError("Invalid transform in variable-layer audit")
        return result

    def project(parent, transform):
        # Compose only the final Z projection. This is exact affine vertex
        # arithmetic, not rotated bounding-box approximations.
        a, b, c, d = parent
        m = transform
        return (a*m[0] + b*m[1] + c*m[2],
                a*m[3] + b*m[4] + c*m[5],
                a*m[6] + b*m[7] + c*m[8],
                a*m[9] + b*m[10] + c*m[11] + d)

    def bounds(path, object_id, projection, ancestors, unit):
        key = path, object_id
        if key in ancestors or len(ancestors) >= 16:
            raise PlanError("Cyclic or over-deep variable-layer component graph")
        cache_key = key, projection
        if cache_key in cache:
            return cache[cache_key]
        _, objects, child_unit = load(path)
        if child_unit != unit:
            raise PlanError("Mixed-unit component graph requires native variable-layer review")
        if object_id not in objects:
            raise PlanError("Missing component resource in variable-layer audit")
        obj = objects[object_id]
        mesh, components = obj.find("{*}mesh"), obj.find("{*}components")
        if (mesh is None) == (components is None):
            raise PlanError("Object must contain either mesh or components in variable-layer audit")
        ranges = []
        if mesh is not None:
            low = high = None
            with archive.open_member(path, max_bytes=MAX_XML_MEMBER_BYTES) as stream:
                for vertex in mesh_vertices(stream, str(object_id)):
                    xyz = tuple(Decimal(vertex.get(axis, "")) for axis in ("x", "y", "z"))
                    if not all(v.is_finite() for v in xyz):
                        raise PlanError("Non-finite mesh vertex in variable-layer audit")
                    z = sum(v * factor for v, factor in zip(xyz, projection[:3])) + projection[3]
                    low = z if low is None else min(low, z)
                    high = z if high is None else max(high, z)
            if low is None:
                raise PlanError("Empty mesh in variable-layer audit")
            ranges.append((low, high))
        else:
            for child in components.findall("{*}component"):
                ranges.append(bounds(_component_path(child, path), identity(child.get("objectid")),
                    project(projection, matrix(child.get("transform"))), ancestors | {key}, unit))
            if not ranges:
                raise PlanError("Empty component object in variable-layer audit")
        result = min(r[0] for r in ranges), max(r[1] for r in ranges)
        cache[cache_key] = result
        return result

    root_path = "3D/3dmodel.model"
    root, _, root_unit = load(root_path)
    build = root.find("{*}build")
    if build is None:
        raise PlanError("Missing build list in variable-layer audit")
    scene_objects = {}
    found = {}
    for item in build.findall("{*}item"):
        path = _component_path(item, root_path)
        object_id = identity(item.get("objectid"))
        key = path, object_id
        index = scene_objects.setdefault(key, len(scene_objects) + 1)
        transform = matrix(item.get("transform"))
        # Absolute instance Z translation cannot change a model's height.
        projection = (transform[2], transform[5], transform[8], Decimal(0))
        low, high = bounds(path, object_id, projection, frozenset(), root_unit)
        found.setdefault(index, set()).add((high - low) * units[root_unit])
    return {index: tuple(sorted(extents)) for index, extents in found.items()}


def audit_process_overrides(
    source_path: str | Path, changed_settings: set[str],
    minimum_height: Decimal | None, maximum_height: Decimal | None,
) -> tuple[list[str], list[str]]:
    archive = ThreeMFArchive(source_path)
    warnings, blockers = [], []
    object_extents: dict[int, tuple[Decimal, ...]] | None = None
    for member in archive.validate().members:
        basename = PurePosixPath(member.name).name.casefold()
        if "layer_height" in basename and basename != "model_settings.config":
            warnings.append(f"Variable-layer data retained in {member.name}; review its heights for the selected nozzle")
            if basename == "layer_heights_profile.txt":
                if object_extents is None:
                    try:
                        object_extents = _mesh_extents_by_object_id(archive)
                    except (InspectorError, ET.ParseError, ValueError, DecimalException) as error:
                        blockers.append(f"Cannot validate variable-layer object linkage: {error}")
                        object_extents = {}
                variable_warnings, variable_blockers = audit_variable_heights(
                    archive.read_member(member.name, max_bytes=MAX_STRUCTURED_MEMBER_BYTES),
                    minimum_height, maximum_height, object_extents,
                )
                warnings.extend(variable_warnings)
                blockers.extend(variable_blockers)
        if basename != "model_settings.config":
            continue
        try:
            root = parse_model_settings(archive.read_member(member.name, max_bytes=MAX_STRUCTURED_MEMBER_BYTES))
        except (ET.ParseError, UnicodeDecodeError, ValueError):
            # Assignment validation already reports this as a write blocker.
            continue
        def visit(element, location):
            tag = _local_name(element.tag)
            if tag in {"object", "part", "plate", "volume", "layer_range"}:
                location = f"{location}/{tag}[{element.get('id', '?')}]"
            if tag == "metadata":
                key, value = element.get("key", ""), element.get("value", "")
                if key in changed_settings:
                    warnings.append(
                        f"Preserved local override {location}: {key}={value!r}; "
                        "it may take precedence over the converted project setting"
                    )
                if key in {"layer_height", "initial_layer_print_height"}:
                    try:
                        height = Decimal(value)
                        valid = height.is_finite() and height > 0
                    except InvalidOperation:
                        valid = False
                    if not valid:
                        blockers.append(f"Invalid local {key}={value!r} at {location}")
                    elif ((minimum_height is not None and height < minimum_height)
                          or (maximum_height is not None and height > maximum_height)):
                        blockers.append(f"Local {key}={value!r} at {location} exceeds selected machine layer-height bounds")
            for child in element:
                visit(child, location)
        visit(root, member.name)
    return sorted(set(warnings)), sorted(set(blockers))


def validate_filament_assignments(
    source_path: str | Path, filament_slots: int
) -> AssignmentValidation:
    archive = ThreeMFArchive(Path(source_path).expanduser().resolve())
    inventory = archive.validate()
    members = tuple(
        member.name
        for member in inventory.members
        if PurePosixPath(member.name).name.casefold() == "model_settings.config"
    )
    warnings: list[str] = []
    blockers: list[str] = []
    assignments: list[int] = []

    if not members:
        warnings.append(
            "No model_settings.config was found; explicit object/part extruder "
            "assignments could not be validated"
        )

    for member in members:
        try:
            root = parse_model_settings(
                archive.read_member(member, max_bytes=MAX_STRUCTURED_MEMBER_BYTES)
            )
        except (ET.ParseError, UnicodeDecodeError, ValueError) as exc:
            blockers.append(f"Cannot validate filament assignments in {member}: {exc}")
            continue
        parents = {child: parent for parent in root.iter() for child in parent}
        for element in root.iter():
            if _local_name(element.tag).casefold() != "metadata":
                continue
            if element.attrib.get("key", "").casefold() != "extruder":
                continue
            raw_value = element.attrib.get("value")
            try:
                value = int(raw_value) if raw_value is not None else 0
            except ValueError:
                blockers.append(
                    f"Non-integer extruder assignment {raw_value!r} in {member}"
                )
                continue
            if value == 0:
                owner = parents.get(element)
                owner_tag = _local_name(owner.tag) if owner is not None else ""
                if owner_tag in {"object", "part"}:
                    inherited = 1
                    ancestor = parents.get(owner) if owner_tag == "part" else None
                    while ancestor is not None:
                        if _local_name(ancestor.tag) == "object":
                            for child in ancestor:
                                if child.get("key", "").casefold() == "extruder":
                                    try:
                                        inherited = int(child.get("value", "0")) or 1
                                    except ValueError:
                                        inherited = -1
                            break
                        ancestor = parents.get(ancestor)
                    value = inherited
                    warnings.append(
                        f"Zero {owner_tag} extruder in {member} uses inherited/default slot {value}; source metadata is preserved"
                    )
            assignments.append(value)
            if value < 1 or value > filament_slots:
                blockers.append(
                    f"Extruder assignment {value} in {member} is outside the "
                    f"available filament slots 1..{filament_slots}"
                )

    return AssignmentValidation(
        filament_slots=filament_slots,
        model_settings_members=members,
        assignments_checked=len(assignments),
        assignments_used=tuple(sorted(set(assignments))),
        warnings=tuple(warnings),
        blockers=tuple(blockers),
    )
