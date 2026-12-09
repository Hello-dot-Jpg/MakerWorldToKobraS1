"""Synthetic BBS scene indexes/component graphs: no downloaded model fixtures."""
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from s1_optimizer.validation import audit_process_overrides
from tests.helpers import make_3mf


def mesh(identity=1, height=2):
    return f'''<object id="{identity}"><mesh><vertices>
    <vertex x="0" y="0" z="0"/><vertex x="4" y="0" z="{height}"/>
    <vertex x="0" y="1" z="0"/></vertices><triangles>
    <triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'''


def model(resources, build="", unit="millimeter"):
    return f'''<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" unit="{unit}">
    <resources>{resources}</resources><build>{build}</build></model>'''.encode()


def component(identity, children):
    return f'<object id="{identity}"><components>{children}</components></object>'


def reference(identity=1, path="/3D/Objects/part.model", transform=None):
    return (f'<component objectid="{identity}" p:path="{path}"'
            + (f' transform="{transform}"' if transform else '') + '/>')


def profile(identity, end):
    return f"object_id={identity}|0;0.12;1;0.20;{end};0.28\n".encode()


class VariableLayerGraphTests(unittest.TestCase):
    def audit(self, root, layers, members=None):
        with tempfile.TemporaryDirectory() as directory:
            extras = {"3D/3dmodel.model": root, "Metadata/layer_heights_profile.txt": layers}
            extras.update(members or {})
            source = make_3mf(Path(directory) / "fixture.3mf", {}, extras)
            before = source.read_bytes()
            result = audit_process_overrides(source, set(), Decimal("0.08"), Decimal("0.28"))
            self.assertEqual(source.read_bytes(), before, "Audit must not rewrite adaptive data")
            return result

    def test_shared_mesh_wrapper_objects_use_scene_indexes(self):
        # Exact failing layout: root objects2/3, shared child mesh1, profiles1/2.
        root = model(component(2, reference()) + component(3, reference()),
                     '<item objectid="2"/><item objectid="3"/>')
        warnings, blockers = self.audit(root, profile(1, 2) + profile(2, 2),
            {"3D/Objects/part.model": model(mesh())})
        self.assertFalse(blockers, blockers)
        self.assertEqual(sum("linkage and mesh Z extent 2" in w for w in warnings), 2)

    def test_build_order_and_file_scoped_ids_not_resource_numbers(self):
        root = model(component(7, reference(path="/3D/a.model"))
                     + component(42, reference(path="/3D/b.model")),
                     '<item objectid="42"/><item objectid="7"/>')
        warnings, blockers = self.audit(root, profile(1, 5) + profile(2, 2),
            {"3D/a.model": model(mesh(height=2)), "3D/b.model": model(mesh(height=5))})
        self.assertFalse(blockers, blockers)
        self.assertTrue(any("object 1:" in w and "extent 5" in w for w in warnings))
        self.assertTrue(any("object 2:" in w and "extent 2" in w for w in warnings))

    def test_unused_same_number_mesh_cannot_hide_endpoint_overrun(self):
        root = model(mesh(1, 100) + component(42, reference(9)), '<item objectid="42"/>')
        _, blockers = self.audit(root, profile(1, 3), {"3D/Objects/part.model": model(mesh(9))})
        self.assertTrue(any("exceeds mesh Z extent 2" in b for b in blockers), blockers)

    def test_profile_id_is_not_a_resource_id_or_build_instance_index(self):
        root = model(mesh(7), '<item objectid="7"/><item objectid="7"/>')
        for identity in (2, 7):
            with self.subTest(identity=identity):
                _, blockers = self.audit(root, profile(identity, 2))
                self.assertTrue(any("no matching built model object" in b for b in blockers))

    def test_repeated_instances_share_one_scene_object(self):
        root = model(mesh(7, 2) + mesh(4, 5),
            '<item objectid="7"/><item objectid="7" transform="1 0 0 0 1 0 0 0 1 10 10 50"/>'
            '<item objectid="4"/>')
        _, blockers = self.audit(root, profile(1, 2) + profile(2, 5))
        self.assertFalse(blockers, blockers)

    def test_differently_scaled_instances_remain_blocked(self):
        root = model(mesh(7), '<item objectid="7"/>'
            '<item objectid="7" transform="1 0 0 0 1 0 0 0 2 0 0 0"/>')
        _, blockers = self.audit(root, profile(1, 2))
        self.assertTrue(any("ambiguous Z extents" in b for b in blockers), blockers)

    def test_component_scale_offsets_and_union_are_measured(self):
        children = reference(transform="1 0 0 0 1 0 0 0 2 0 0 3")
        children += reference(transform="1 0 0 0 1 0 0 0 1 0 0 10")
        root = model(component(42, children), '<item objectid="42"/>')
        members = {"3D/Objects/part.model": model(mesh())}
        _, blockers = self.audit(root, profile(1, 9), members)
        self.assertFalse(blockers, blockers)  # union[3..7,10..12] has height9
        _, blockers = self.audit(root, profile(1, 10), members)
        self.assertTrue(any("exceeds mesh Z extent 9" in b for b in blockers))

    def test_nested_rotation_and_build_scale_use_actual_vertices(self):
        rotated = "0 0 1 0 1 0 -1 0 0 0 0 0"  # Z becomes original X (range4).
        child = model(component(8, reference(path="/3D/leaf.model", transform=rotated)))
        root = model(component(42, reference(8, "/3D/middle.model")),
            '<item objectid="42" transform="1 0 0 0 1 0 0 0 3 0 0 100"/>')
        warnings, blockers = self.audit(root, profile(1, 12),
            {"3D/middle.model": child, "3D/leaf.model": model(mesh())})
        self.assertFalse(blockers, blockers)
        self.assertTrue(any("extent 12" in w for w in warnings))

    def test_uniform_model_units_are_converted_to_mm(self):
        _, blockers = self.audit(model(mesh(), '<item objectid="1"/>', "centimeter"), profile(1, 20))
        self.assertFalse(blockers, blockers)

    def test_invalid_graphs_never_silently_pass(self):
        cases = {
            "missing object": (model(component(2, reference(99)), '<item objectid="2"/>'),
                {"3D/Objects/part.model": model(mesh())}),
            "missing file": (model(component(2, reference()), '<item objectid="2"/>'), {}),
            "cycle": (model(component(2, reference(2, "/3D/3dmodel.model")), '<item objectid="2"/>'), {}),
            "unsafe path": (model(component(2, reference(path="../outside.model")), '<item objectid="2"/>'), {}),
            "bad transform": (model(component(2, reference(transform="1 0 NaN")), '<item objectid="2"/>'), {}),
            "nonfinite vertex": (model(mesh().replace('z="2"', 'z="NaN"'), '<item objectid="1"/>'), {}),
            "duplicate ID": (model(mesh() + mesh(), '<item objectid="1"/>'), {}),
            "mixed units": (model(component(2, reference()), '<item objectid="2"/>'),
                {"3D/Objects/part.model": model(mesh(), unit="inch")}),
            "entities": (model(mesh(), '<item objectid="1"/>').replace(b'<model',
                b'<!DOCTYPE model [<!ENTITY x "bad">]><model', 1), {}),
        }
        for label, (root, members) in cases.items():
            with self.subTest(label=label):
                _, blockers = self.audit(root, profile(1, 2), members)
                self.assertTrue(any("Cannot validate" in b for b in blockers), blockers)

    def test_nozzle_height_limits_still_block(self):
        _, blockers = self.audit(model(mesh(), '<item objectid="1"/>'),
                                b"object_id=1|0;0.12;1;0.50;2;0.28\n")
        self.assertTrue(any("outside selected machine bounds" in b for b in blockers))
