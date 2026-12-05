import bpy
import bmesh
from mathutils import Vector, Matrix
from rigify.base_rig import BaseRig, stage
from rigify.utils.naming import make_derived_name, org, strip_org
from rigify.utils.bones import TypedBoneDict
from rigify.utils.widgets_basic import (
    create_circle_widget,
    create_sphere_widget,
    create_cube_widget,
)


def _smoothstep(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


class Rig(BaseRig):
    """
    Proxy-mesh driven loop/curve rig:
    - Generates a separated helper mesh from a target object's vertex group.
    - Places vertex-parented Empties on every vertex, tracked by MCH bones from the main ORG bone,
      driving world-oriented output DEF bones.
    - Drives the helper mesh with corner, upper/lower (center + left/right offset), and optional
      division DEF/CTRL bones with smooth normalized weights.
    """

    class CtrlBones(BaseRig.CtrlBones):
        master: str
        upper: str
        lower: str
        upper_tweaks: list[str]
        lower_tweaks: list[str]
        corners: list[str]
        divisions: list[str]

    class MchBones(BaseRig.MchBones):
        track: list[str]
        upper: str
        lower: str
        corners: list[str]

    class DeformBones(TypedBoneDict):
        main: list[str]
        upper: list[str]
        lower: list[str]
        corners: list[str]
        divisions: list[str]

    bones: BaseRig.ToplevelBones[
        list[str],
        'Rig.CtrlBones',
        'Rig.MchBones',
        'Rig.DeformBones',
    ]

    def find_org_bones(self, pose_bone) -> list[str]:
        return [pose_bone.name]

    def _resolve_org_bone(self, name: str) -> str | None:
        if not name:
            return None
        org_candidate = org(name)
        if org_candidate in self.obj.pose.bones:
            return org_candidate
        if name in self.obj.pose.bones:
            return name
        return None

    def initialize(self):
        super().initialize()
        self.org_bone = self.bones.org[0]
        self.rig_parent_bone = self.get_bone(self.org_bone).parent

        target_obj = self.params.target_object
        vgroup_name = self.params.vertex_group

        if not target_obj or target_obj.type != 'MESH':
            self.raise_error("A valid Mesh Object must be specified in rig parameters.")
        if not vgroup_name or vgroup_name not in target_obj.vertex_groups:
            self.raise_error(f"Vertex group '{vgroup_name}' not found on '{target_obj.name}'.")

        self.target_obj = target_obj
        self.vgroup_name = vgroup_name

        # Extract subgraph from vertex group and detect whether it forms a closed loop
        self._extract_and_validate_topology()

        # Build separated helper mesh and vertex-parented Empties without bpy.ops
        self.helper_mesh = None
        self.empties: list[bpy.types.Object] = []
        self._create_helper_mesh_and_empties()

    def _extract_and_validate_topology(self):
        mesh = self.target_obj.data
        vg_main_idx = self.target_obj.vertex_groups[self.vgroup_name].index
        mat_to_arm = self.obj.matrix_world.inverted() @ self.target_obj.matrix_world

        # 1. Gather vertices in the main vertex group
        orig_to_new: dict[int, int] = {}
        self.vert_positions: list[Vector] = []
        orig_indices: list[int] = []

        for v in mesh.vertices:
            weight = 0.0
            for g in v.groups:
                if g.group == vg_main_idx:
                    weight = g.weight
                    break
            if weight > 0.0:
                new_idx = len(orig_indices)
                orig_to_new[v.index] = new_idx
                orig_indices.append(v.index)
                self.vert_positions.append(mat_to_arm @ v.co)

        num_verts = len(orig_indices)
        if num_verts < 3:
            self.raise_error(f"Vertex group '{self.vgroup_name}' must contain at least 3 vertices.")

        # 2. Gather edges whose endpoints both lie inside the vertex group
        self.sub_edges: list[tuple[int, int]] = []
        adj: list[list[int]] = [[] for _ in range(num_verts)]

        for e in mesh.edges:
            v1, v2 = e.vertices[0], e.vertices[1]
            if v1 in orig_to_new and v2 in orig_to_new:
                n1, n2 = orig_to_new[v1], orig_to_new[v2]
                self.sub_edges.append((n1, n2))
                adj[n1].append(n2)
                adj[n2].append(n1)

        # Gather faces whose vertices all lie inside the vertex group
        self.sub_faces: list[tuple[int, ...]] = []
        for p in mesh.polygons:
            if all(v in orig_to_new for v in p.vertices):
                self.sub_faces.append(tuple(orig_to_new[v] for v in p.vertices))

        # Check connectivity & loop vs open chain
        visited = set()
        stack = [0]
        while stack:
            curr = stack.pop()
            if curr not in visited:
                visited.add(curr)
                stack.extend(n for n in adj[curr] if n not in visited)

        endpoints = [i for i, nbrs in enumerate(adj) if len(nbrs) == 1]
        is_connected = len(visited) == num_verts

        if is_connected and len(endpoints) == 0 and len(self.sub_edges) >= num_verts:
            self.is_loop = True
        elif is_connected and len(endpoints) == 2:
            self.is_loop = False
        elif len(self.sub_edges) == 0:
            self.is_loop = False
        else:
            self.raise_error(
                f"Vertices in '{self.vgroup_name}' must form a single continuous loop or open chain."
            )

        # 3. Validate Top / Bottom controller bones
        upper_name = self.params.upper_ctrl_bone.strip()
        lower_name = self.params.lower_ctrl_bone.strip()

        if self.is_loop:
            if not upper_name or not lower_name:
                self.raise_error(
                    "Vertex group forms a loop: both Upper and Lower controller bones must be set."
                )
            self.upper_org = self._resolve_org_bone(upper_name)
            self.lower_org = self._resolve_org_bone(lower_name)
            if not self.upper_org:
                self.raise_error(f"Upper controller bone '{upper_name}' not found in armature.")
            if not self.lower_org:
                self.raise_error(f"Lower controller bone '{lower_name}' not found in armature.")
            if self.get_bone_parent(self.upper_org) != self.org_bone:
                self.raise_error(
                    f"Upper bone '{upper_name}' must be parented to '{strip_org(self.org_bone)}'."
                )
            if self.get_bone_parent(self.lower_org) != self.org_bone:
                self.raise_error(
                    f"Lower bone '{lower_name}' must be parented to '{strip_org(self.org_bone)}'."
                )
        else:
            if bool(upper_name) == bool(lower_name):
                self.raise_error(
                    "Vertex group is not a loop: set either Upper OR Lower controller bone (not both)."
                )
            self.upper_org = self._resolve_org_bone(upper_name) if upper_name else None
            self.lower_org = self._resolve_org_bone(lower_name) if lower_name else None
            active_name = upper_name or lower_name
            active_org = self.upper_org or self.lower_org
            if not active_org:
                self.raise_error(f"Controller bone '{active_name}' not found in armature.")
            if self.get_bone_parent(active_org) != self.org_bone:
                self.raise_error(
                    f"Controller bone '{active_name}' must be parented to '{strip_org(self.org_bone)}'."
                )

        self.has_upper = self.upper_org is not None
        self.has_lower = self.lower_org is not None

        # 4. Validate or find Left and Right corner vertices
        if self.is_loop:
            cl_name = self.params.corner_l_vgroup.strip()
            cr_name = self.params.corner_r_vgroup.strip()
            if not cl_name or cl_name not in self.target_obj.vertex_groups:
                self.raise_error("Loop detected: valid Left Corner Vertex Group must be set.")
            if not cr_name or cr_name not in self.target_obj.vertex_groups:
                self.raise_error("Loop detected: valid Right Corner Vertex Group must be set.")

            cl_orig = self._get_single_vgroup_vertex(cl_name)
            cr_orig = self._get_single_vgroup_vertex(cr_name)

            if cl_orig not in orig_to_new:
                self.raise_error(
                    f"Left corner vertex from '{cl_name}' is not in main group '{self.vgroup_name}'."
                )
            if cr_orig not in orig_to_new:
                self.raise_error(
                    f"Right corner vertex from '{cr_name}' is not in main group '{self.vgroup_name}'."
                )
            if cl_orig == cr_orig:
                self.raise_error("Left and Right corner vertex groups must point to different vertices.")

            self.corner_l_idx = orig_to_new[cl_orig]
            self.corner_r_idx = orig_to_new[cr_orig]
        else:
            # Take the two end vertices of the open chain (or closest vertices to bone ends)
            if len(endpoints) == 2:
                e0, e1 = endpoints[0], endpoints[1]
            else:
                active_bone = self.get_bone(self.upper_org or self.lower_org)
                e0 = min(range(num_verts), key=lambda i: (self.vert_positions[i] - active_bone.head).length_squared)
                e1 = min(range(num_verts), key=lambda i: (self.vert_positions[i] - active_bone.tail).length_squared)

            # In Blender armature space, +X is Left (.L) and -X is Right (.R)
            if self.vert_positions[e0].x >= self.vert_positions[e1].x:
                self.corner_l_idx, self.corner_r_idx = e0, e1
            else:
                self.corner_l_idx, self.corner_r_idx = e1, e0

        # 5. Build ordered vertex arcs from Left Corner -> Right Corner
        self._build_ordered_arcs(adj)

    def _get_single_vgroup_vertex(self, vg_name: str) -> int:
        vg_idx = self.target_obj.vertex_groups[vg_name].index
        matches = [
            v.index
            for v in self.target_obj.data.vertices
            if any(g.group == vg_idx and g.weight > 0.0 for g in v.groups)
        ]
        if len(matches) != 1:
            self.raise_error(
                f"Corner vertex group '{vg_name}' must contain exactly 1 vertex (found {len(matches)})."
            )
        return matches[0]

    def _shortest_path(self, adj: list[list[int]], start: int, goal: int, blocked: set[int] | None = None) -> list[int]:
        blocked = blocked or set()
        queue = [[start]]
        visited = {start} | blocked
        while queue:
            path = queue.pop(0)
            node = path[-1]
            if node == goal:
                return path
            for nxt in adj[node]:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(path + [nxt])
        return []

    def _build_ordered_arcs(self, adj: list[list[int]]):
        self.upper_arc: list[int] = []
        self.lower_arc: list[int] = []

        if self.is_loop:
            path1 = self._shortest_path(adj, self.corner_l_idx, self.corner_r_idx)
            if len(path1) < 2:
                self.raise_error("Could not trace first loop half between Left and Right corners.")
            blocked_mid = set(path1[1:-1])
            path2 = self._shortest_path(adj, self.corner_l_idx, self.corner_r_idx, blocked=blocked_mid)
            if len(path2) < 2:
                self.raise_error("Could not trace second loop half between Left and Right corners.")

            # Determine which path corresponds to Upper vs Lower using the ORG heads
            up_head = self.get_bone(self.upper_org).head
            lo_head = self.get_bone(self.lower_org).head
            up_dir = (up_head - lo_head).normalized()

            mid1 = sum((self.vert_positions[i] for i in path1[1:-1]), Vector()) / max(1, len(path1) - 2)
            mid2 = sum((self.vert_positions[i] for i in path2[1:-1]), Vector()) / max(1, len(path2) - 2)

            if (mid1 - lo_head).dot(up_dir) >= (mid2 - lo_head).dot(up_dir):
                self.upper_arc = path1
                self.lower_arc = path2
            else:
                self.upper_arc = path2
                self.lower_arc = path1
        else:
            if self.sub_edges:
                path = self._shortest_path(adj, self.corner_l_idx, self.corner_r_idx)
            else:
                # Fallback ordering by X coordinate from Left (+X) to Right (-X)
                path = sorted(range(len(self.vert_positions)), key=lambda i: -self.vert_positions[i].x)

            if self.has_upper:
                self.upper_arc = path
            else:
                self.lower_arc = path

    def _create_helper_mesh_and_empties(self):
        base_name = strip_org(self.org_bone)
        mesh_data = bpy.data.meshes.new(name=f"MESH_{base_name}_proxy")
        mesh_data.from_pydata(self.vert_positions, self.sub_edges, self.sub_faces)
        mesh_data.update()

        helper_obj = bpy.data.objects.new(name=f"RIG_{base_name}_proxy", object_data=mesh_data)
        self.generator.collection.objects.link(helper_obj)
        helper_obj.parent = self.obj
        helper_obj.matrix_parent_inverse = Matrix.Identity(4)
        helper_obj.matrix_basis = Matrix.Identity(4)
        helper_obj.hide_render = True
        helper_obj.display_type = 'WIRE'
        self.helper_mesh = helper_obj

        # Create vertex-parented Empties directly via data API (no mode switching)
        for i in range(len(self.vert_positions)):
            empty = bpy.data.objects.new(name=f"EMPT_{base_name}_vtx_{i:03d}", object_data=None)
            self.generator.collection.objects.link(empty)
            empty.empty_display_type = 'PLAIN_AXES'
            empty.empty_display_size = 0.01
            empty.hide_render = True

            empty.parent = helper_obj
            empty.parent_type = 'VERTEX'
            empty.parent_vertices = [i, 0, 0]
            empty.matrix_parent_inverse = Matrix.Identity(4)
            empty.matrix_basis = Matrix.Identity(4)
            self.empties.append(empty)

    def _make_world_oriented_bone(self, name: str, pos: Vector, length: float = 0.02) -> str:
        bone_name = self.copy_bone(self.org_bone, name)
        eb = self.get_bone(bone_name)
        eb.head = pos.copy()
        eb.tail = pos + Vector((0.0, length, 0.0))
        eb.roll = 0.0
        return bone_name

    def _compute_arc_parameters(self, arc: list[int]) -> list[float]:
        dists = [0.0]
        for i in range(1, len(arc)):
            seg_len = (self.vert_positions[arc[i]] - self.vert_positions[arc[i - 1]]).length
            dists.append(dists[-1] + seg_len)
        total = dists[-1] if dists[-1] > 1e-8 else 1.0
        return [d / total for d in dists]

    def _sample_point_on_arc(self, arc: list[int], s_vals: list[float], target_s: float) -> Vector:
        if target_s <= 0.0:
            return self.vert_positions[arc[0]].copy()
        if target_s >= 1.0:
            return self.vert_positions[arc[-1]].copy()
        for i in range(len(s_vals) - 1):
            s0, s1 = s_vals[i], s_vals[i + 1]
            if s0 <= target_s <= s1:
                span = s1 - s0
                t = (target_s - s0) / span if span > 1e-8 else 0.0
                return self.vert_positions[arc[i]].lerp(self.vert_positions[arc[i + 1]], t)
        return self.vert_positions[arc[-1]].copy()

    def _project_point_to_arc_s(self, arc: list[int], s_vals: list[float], pt: Vector) -> float:
        best_dist_sq = float('inf')
        best_s = 0.5
        for i in range(len(arc) - 1):
            a = self.vert_positions[arc[i]]
            b = self.vert_positions[arc[i + 1]]
            ab = b - a
            ab_len_sq = ab.length_squared
            t = max(0.0, min(1.0, (pt - a).dot(ab) / ab_len_sq)) if ab_len_sq > 1e-10 else 0.0
            proj = a + ab * t
            d_sq = (pt - proj).length_squared
            if d_sq < best_dist_sq:
                best_dist_sq = d_sq
                best_s = s_vals[i] + t * (s_vals[i + 1] - s_vals[i])
        return best_s

    @stage.generate_bones
    def make_mechanism_and_deform_bones(self):
        base_name = strip_org(self.org_bone)
        offset = self.params.side_offset
        divisions = self.params.divisions

        # 1. Master CTRL copied from main ORG bone
        self.bones.ctrl.master = self.copy_bone(
            self.org_bone, make_derived_name(self.org_bone, 'ctrl')
        )

        # 2. Per-vertex MCH tracking bones & world-oriented output DEF bones
        self.bones.mch.track = []
        self.bones.deform.main = []

        for i, v_pos in enumerate(self.vert_positions):
            mch_name = self.copy_bone(
                self.org_bone, make_derived_name(self.org_bone, 'mch', f'_track_{i:03d}')
            )
            mch_eb = self.get_bone(mch_name)
            mch_eb.tail = v_pos.copy()
            mch_eb.roll = 0.0
            self.bones.mch.track.append(mch_name)

            def_name = self._make_world_oriented_bone(
                make_derived_name(self.org_bone, 'def', f'_vtx_{i:03d}'), v_pos
            )
            self.bones.deform.main.append(def_name)

        # 3. Corner DEF, CTRL, and MCH bones (Left = index 0, Right = index 1)
        self.bones.deform.corners = []
        self.bones.ctrl.corners = []
        self.bones.mch.corners = []

        corner_specs = [
            ('.L', self.vert_positions[self.corner_l_idx]),
            ('.R', self.vert_positions[self.corner_r_idx]),
        ]
        for side_suffix, c_pos in corner_specs:
            def_c = self._make_world_oriented_bone(
                make_derived_name(self.org_bone, 'def', f'_corner{side_suffix}'), c_pos, length=0.03
            )
            ctrl_c = self.copy_bone(
                def_c, make_derived_name(self.org_bone, 'ctrl', f'_corner{side_suffix}')
            )
            mch_c = self.copy_bone(
                def_c, make_derived_name(self.org_bone, 'mch', f'_corner{side_suffix}')
            )
            self.bones.deform.corners.append(def_c)
            self.bones.ctrl.corners.append(ctrl_c)
            self.bones.mch.corners.append(mch_c)

        # 4. Upper & Lower CTRL, MCH, and 3 DEF bones (Left, Mid, Right) + sub-CTRLs
        self.bones.deform.upper = []
        self.bones.ctrl.upper_tweaks = []
        if self.has_upper:
            self.bones.ctrl.upper = self.copy_bone(
                self.upper_org, make_derived_name(self.upper_org, 'ctrl')
            )
            self.bones.mch.upper = self.copy_bone(
                self.upper_org, make_derived_name(self.upper_org, 'mch')
            )
            self.bones.deform.upper, self.bones.ctrl.upper_tweaks = self._create_lip_triplet(
                self.upper_org, offset
            )

        self.bones.deform.lower = []
        self.bones.ctrl.lower_tweaks = []
        if self.has_lower:
            self.bones.ctrl.lower = self.copy_bone(
                self.lower_org, make_derived_name(self.lower_org, 'ctrl')
            )
            self.bones.mch.lower = self.copy_bone(
                self.lower_org, make_derived_name(self.lower_org, 'mch')
            )
            self.bones.deform.lower, self.bones.ctrl.lower_tweaks = self._create_lip_triplet(
                self.lower_org, offset
            )

        # 5. Division DEF & CTRL bones between corners and upper/lower side DEF bones
        self.bones.deform.divisions = []
        self.bones.ctrl.divisions = []
        self._upper_div_l: list[str] = []
        self._upper_div_r: list[str] = []
        self._lower_div_l: list[str] = []
        self._lower_div_r: list[str] = []

        if divisions > 0:
            if self.has_upper:
                up_s = self._compute_arc_parameters(self.upper_arc)
                s_up_l = self._project_point_to_arc_s(
                    self.upper_arc, up_s, self.get_bone(self.bones.deform.upper[0]).head
                )
                s_up_r = self._project_point_to_arc_s(
                    self.upper_arc, up_s, self.get_bone(self.bones.deform.upper[2]).head
                )
                self._upper_div_l = self._create_arc_divisions(
                    f"{base_name}_upper_div.L", self.upper_arc, up_s, 0.0, s_up_l, divisions
                )
                self._upper_div_r = self._create_arc_divisions(
                    f"{base_name}_upper_div.R", self.upper_arc, up_s, s_up_r, 1.0, divisions
                )

            if self.has_lower:
                lo_s = self._compute_arc_parameters(self.lower_arc)
                s_lo_l = self._project_point_to_arc_s(
                    self.lower_arc, lo_s, self.get_bone(self.bones.deform.lower[0]).head
                )
                s_lo_r = self._project_point_to_arc_s(
                    self.lower_arc, lo_s, self.get_bone(self.bones.deform.lower[2]).head
                )
                self._lower_div_l = self._create_arc_divisions(
                    f"{base_name}_lower_div.L", self.lower_arc, lo_s, 0.0, s_lo_l, divisions
                )
                self._lower_div_r = self._create_arc_divisions(
                    f"{base_name}_lower_div.R", self.lower_arc, lo_s, s_lo_r, 1.0, divisions
                )

    def _create_lip_triplet(self, src_org: str, offset: float) -> tuple[list[str], list[str]]:
        src_eb = self.get_bone(src_org)
        head = src_eb.head.copy()
        tail = src_eb.tail.copy()
        roll = src_eb.roll

        # Ensure lateral axis points toward Left Corner (+X side)
        x_axis = src_eb.x_axis.normalized()
        l_dir = self.vert_positions[self.corner_l_idx] - self.vert_positions[self.corner_r_idx]
        if l_dir.length_squared > 1e-8 and x_axis.dot(l_dir) < 0.0:
            x_axis = -x_axis

        def_list: list[str] = []
        ctrl_list: list[str] = []

        # Order: Left (+offset), Mid (0), Right (-offset)
        for tag, shift in (('_L', offset), ('_M', 0.0), ('_R', -offset)):
            delta = x_axis * shift
            def_b = self.copy_bone(src_org, make_derived_name(src_org, 'def', tag))
            eb = self.get_bone(def_b)
            eb.head = head + delta
            eb.tail = tail + delta
            eb.roll = roll

            ctrl_b = self.copy_bone(def_b, make_derived_name(src_org, 'ctrl', tag))
            def_list.append(def_b)
            ctrl_list.append(ctrl_b)

        return def_list, ctrl_list

    def _create_arc_divisions(
        self,
        tag_base: str,
        arc: list[int],
        s_vals: list[float],
        s_start: float,
        s_end: float,
        count: int,
    ) -> list[str]:
        created_defs: list[str] = []
        for k in range(1, count + 1):
            frac = k / (count + 1)
            s_pos = s_start + frac * (s_end - s_start)
            pos = self._sample_point_on_arc(arc, s_vals, s_pos)

            def_b = self._make_world_oriented_bone(
                make_derived_name(tag_base, 'def', f'_{k:02d}'), pos, length=0.025
            )
            ctrl_b = self.copy_bone(
                def_b, make_derived_name(tag_base, 'ctrl', f'_{k:02d}')
            )
            self.bones.deform.divisions.append(def_b)
            self.bones.ctrl.divisions.append(ctrl_b)
            created_defs.append(def_b)
        return created_defs

    @stage.parent_bones
    def parent_bones_stage(self):
        master_ctrl = self.bones.ctrl.master

        # Master CTRL & main ORG hierarchy
        self.set_bone_parent(master_ctrl, self.rig_parent_bone)
        self.set_bone_parent(self.org_bone, master_ctrl)

        # Per-vertex MCH tracking bones & output DEF bones
        for mch_t, def_m in zip(self.bones.mch.track, self.bones.deform.main):
            self.set_bone_parent(mch_t, self.org_bone)
            self.set_bone_parent(def_m, mch_t, use_connect=False)

        # Corners: MCH parented to rig_parent_bone, CTRL parented to master CTRL, DEF to CTRL
        for mch_c, ctrl_c, def_c in zip(
            self.bones.mch.corners, self.bones.ctrl.corners, self.bones.deform.corners
        ):
            self.set_bone_parent(mch_c, self.rig_parent_bone)
            self.set_bone_parent(ctrl_c, master_ctrl)
            self.set_bone_parent(def_c, ctrl_c)

        # Upper: MCH to rig_parent_bone, CTRL to master CTRL, sub-CTRLs to upper CTRL, DEFs to sub-CTRLs
        if self.has_upper:
            self.set_bone_parent(self.bones.mch.upper, self.rig_parent_bone)
            self.set_bone_parent(self.bones.ctrl.upper, master_ctrl)
            self.set_bone_parent(self.upper_org, self.bones.ctrl.upper)
            for ctrl_t, def_u in zip(self.bones.ctrl.upper_tweaks, self.bones.deform.upper):
                self.set_bone_parent(ctrl_t, self.bones.ctrl.upper)
                self.set_bone_parent(def_u, ctrl_t)

        # Lower: MCH to rig_parent_bone, CTRL to master CTRL, sub-CTRLs to lower CTRL, DEFs to sub-CTRLs
        if self.has_lower:
            self.set_bone_parent(self.bones.mch.lower, self.rig_parent_bone)
            self.set_bone_parent(self.bones.ctrl.lower, master_ctrl)
            self.set_bone_parent(self.lower_org, self.bones.ctrl.lower)
            for ctrl_t, def_l in zip(self.bones.ctrl.lower_tweaks, self.bones.deform.lower):
                self.set_bone_parent(ctrl_t, self.bones.ctrl.lower)
                self.set_bone_parent(def_l, ctrl_t)

        # Divisions: CTRLs parented to master CTRL, DEFs parented to their CTRLs
        for ctrl_d, def_d in zip(self.bones.ctrl.divisions, self.bones.deform.divisions):
            self.set_bone_parent(ctrl_d, master_ctrl)
            self.set_bone_parent(def_d, ctrl_d)

    @stage.configure_bones
    def configure_bones_stage(self):
        self.copy_bone_properties(self.org_bone, self.bones.ctrl.master)
        if self.has_upper:
            self.copy_bone_properties(self.upper_org, self.bones.ctrl.upper)
        if self.has_lower:
            self.copy_bone_properties(self.lower_org, self.bones.ctrl.lower)

    @stage.rig_bones
    def rig_bones_stage(self):
        # 1. Damped Track on each MCH tracking bone pointing at its vertex-parented Empty
        for mch_t, empty in zip(self.bones.mch.track, self.empties):
            con = self.make_constraint(mch_t, 'DAMPED_TRACK')
            con.target = empty
            con.track_axis = 'TRACK_Y'

        # 2. Local BEFORE_FULL Copy Transforms on Upper, Lower, and Corner CTRLs from their MCH sockets
        local_before_pairs: list[tuple[str, str]] = list(
            zip(self.bones.ctrl.corners, self.bones.mch.corners)
        )
        if self.has_upper:
            local_before_pairs.append((self.bones.ctrl.upper, self.bones.mch.upper))
        if self.has_lower:
            local_before_pairs.append((self.bones.ctrl.lower, self.bones.mch.lower))

        for ctrl_bone, mch_bone in local_before_pairs:
            self.make_constraint(
                ctrl_bone,
                'COPY_TRANSFORMS',
                mch_bone,
                owner_space='LOCAL',
                target_space='LOCAL',
                mix_mode='BEFORE_FULL',
            )

    @stage.generate_widgets
    def generate_widgets(self):
        create_cube_widget(self.obj, self.bones.ctrl.master, radius=0.5)

        for ctrl_c in self.bones.ctrl.corners:
            create_sphere_widget(self.obj, ctrl_c, radius=0.2)

        if self.has_upper:
            create_circle_widget(self.obj, self.bones.ctrl.upper, radius=0.35)
            for ctrl_t in self.bones.ctrl.upper_tweaks:
                create_circle_widget(self.obj, ctrl_t, radius=0.12)

        if self.has_lower:
            create_circle_widget(self.obj, self.bones.ctrl.lower, radius=0.35)
            for ctrl_t in self.bones.ctrl.lower_tweaks:
                create_circle_widget(self.obj, ctrl_t, radius=0.12)

        for ctrl_d in self.bones.ctrl.divisions:
            create_circle_widget(self.obj, ctrl_d, radius=0.12)

    @stage.finalize
    def finalize_proxy_mesh_skinning(self):
        """Assigns smooth normalized vertex group weights and Armature modifier to the proxy mesh."""
        if not self.helper_mesh:
            return

        # Collect all driver DEF bones that influence the proxy mesh
        driver_defs: list[str] = (
            list(self.bones.deform.corners)
            + list(self.bones.deform.upper)
            + list(self.bones.deform.lower)
            + list(self.bones.deform.divisions)
        )
        vg_map = {
            def_name: self.helper_mesh.vertex_groups.new(name=def_name)
            for def_name in driver_defs
        }

        def weight_arc(
            arc: list[int],
            def_triplet: list[str],
            div_l: list[str],
            div_r: list[str],
        ):
            s_vals = self._compute_arc_parameters(arc)
            pb = self.obj.pose.bones

            # Ordered driver DEF sequence along the arc from Left Corner (s=0) to Right Corner (s=1)
            ordered_bones = (
                [self.bones.deform.corners[0]]
                + div_l
                + [def_triplet[0], def_triplet[1], def_triplet[2]]
                + div_r
                + [self.bones.deform.corners[1]]
            )

            # Calculate arc-length position s_k for every driver bone
            bone_s: list[float] = [0.0]
            for b_name in ordered_bones[1:-1]:
                pos = pb[b_name].bone.head_local
                bone_s.append(self._project_point_to_arc_s(arc, s_vals, pos))
            bone_s.append(1.0)

            # Enforce strictly monotonic s values along the arc
            for idx in range(1, len(bone_s) - 1):
                bone_s[idx] = max(bone_s[idx - 1] + 1e-4, min(1.0 - 1e-4 * (len(bone_s) - 1 - idx), bone_s[idx]))

            # Assign smooth weights for every vertex on this arc
            for v_idx, s_v in zip(arc, s_vals):
                if s_v <= bone_s[0]:
                    vg_map[ordered_bones[0]].add([v_idx], 1.0, 'REPLACE')
                    continue
                if s_v >= bone_s[-1]:
                    vg_map[ordered_bones[-1]].add([v_idx], 1.0, 'REPLACE')
                    continue

                for seg in range(len(bone_s) - 1):
                    s0, s1 = bone_s[seg], bone_s[seg + 1]
                    if s0 <= s_v <= s1:
                        span = s1 - s0
                        t = (s_v - s0) / span if span > 1e-8 else 0.0
                        w_next = _smoothstep(t)
                        w_prev = 1.0 - w_next
                        if w_prev > 0.0:
                            vg_map[ordered_bones[seg]].add([v_idx], w_prev, 'REPLACE')
                        if w_next > 0.0:
                            vg_map[ordered_bones[seg + 1]].add([v_idx], w_next, 'REPLACE')
                        break

        if self.has_upper:
            weight_arc(
                self.upper_arc,
                self.bones.deform.upper,
                self._upper_div_l,
                self._upper_div_r,
            )

        if self.has_lower:
            weight_arc(
                self.lower_arc,
                self.bones.deform.lower,
                self._lower_div_l,
                self._lower_div_r,
            )

        # Bind proxy mesh to the generated armature
        arm_mod = self.helper_mesh.modifiers.new(name="Armature", type='ARMATURE')
        arm_mod.object = self.obj
        arm_mod.use_vertex_groups = True

    @classmethod
    def add_parameters(cls, params):
        super().add_parameters(params)

        params.target_object = bpy.props.PointerProperty(
            type=bpy.types.Object,
            name="Target Mesh",
            description="Mesh object containing the vertex group to extract",
            poll=lambda self, obj: obj.type == 'MESH',
        )
        params.vertex_group = bpy.props.StringProperty(
            name="Vertex Group",
            description="Main vertex group defining the loop or curve",
        )
        params.upper_ctrl_bone = bpy.props.StringProperty(
            name="Upper Controller Bone",
            description="Metarig bone for the upper controller (parented to this rig's main bone)",
        )
        params.lower_ctrl_bone = bpy.props.StringProperty(
            name="Lower Controller Bone",
            description="Metarig bone for the lower controller (parented to this rig's main bone)",
        )
        params.corner_l_vgroup = bpy.props.StringProperty(
            name="Left Corner Vertex Group",
            description="Single-vertex group on the left corner (required when vertex group is a loop)",
        )
        params.corner_r_vgroup = bpy.props.StringProperty(
            name="Right Corner Vertex Group",
            description="Single-vertex group on the right corner (required when vertex group is a loop)",
        )
        params.side_offset = bpy.props.FloatProperty(
            name="Side DEF Offset",
            default=0.02,
            min=0.0001,
            description="Lateral offset for the left and right DEF bones flanking the upper/lower controllers",
        )
        params.divisions = bpy.props.IntProperty(
            name="Division Bones",
            default=1,
            min=0,
            description="Number of intermediate DEF/CTRL bones between corners and upper/lower side bones",
        )

    @classmethod
    def parameters_ui(cls, layout, params):
        super().parameters_ui(layout, params)

        box = layout.box()
        box.label(text="Source Geometry:")
        box.prop(params, "target_object")
        box.prop(params, "vertex_group")

        box2 = layout.box()
        box2.label(text="Controller Bones:")
        box2.prop(params, "upper_ctrl_bone")
        box2.prop(params, "lower_ctrl_bone")

        box3 = layout.box()
        box3.label(text="Loop Corner Vertex Groups:")
        box3.prop(params, "corner_l_vgroup")
        box3.prop(params, "corner_r_vgroup")

        box4 = layout.box()
        box4.label(text="Deformation Layout:")
        box4.prop(params, "side_offset")
        box4.prop(params, "divisions")