
import re
import bpy
from bpy.types import PoseBone
from mathutils import Vector
from rna_prop_ui import rna_idprop_ui_create

from rigify.base_rig import BaseRig, stage
from rigify.utils.bones import align_bone_z_axis, BoneUtilityMixin, TypedBoneDict
from rigify.utils.naming import (
    make_derived_name,
    org_name,
    strip_org,
    get_name_base_and_sides,
    Side,
    strip_trailing_number,
)
from rigify.utils.widgets_basic import create_circle_widget, create_limb_widget


ROLL_AXIS_ITEMS = [
    ('Z', '+Z Axis', 'Bone local +Z axis'),
    ('-Z', '-Z Axis', 'Bone local -Z axis'),
    ('X', '+X Axis', 'Bone local +X axis'),
    ('-X', '-X Axis', 'Bone local -X axis'),
]


def add_single_prop_var(driver, var_name: str, target_obj, data_path: str):
    var = driver.variables.new()
    var.name = var_name
    var.type = 'SINGLE_PROP'
    var.targets[0].id = target_obj
    var.targets[0].data_path = data_path
    return var


def add_rot_diff_var(driver, var_name: str, target_obj, bone_a: str, bone_b: str):
    var = driver.variables.new()
    var.name = var_name
    var.type = 'ROTATION_DIFF'
    var.targets[0].id = target_obj
    var.targets[0].bone_target = bone_a
    var.targets[1].id = target_obj
    var.targets[1].bone_target = bone_b
    return var


class Rig(BaseRig):
    """Two-axis skirt collision rig with gravity-isolated Z-follow and .L/.R/.B orientation support."""

    class OrgBones(TypedBoneDict):
        main: str
        skirt: list[str]

    class CtrlBones(TypedBoneDict):
        master: str
        skirt: list[str]

    class MchBones(TypedBoneDict):
        follow: str
        leg_rest: list[str]
        leg_dt: list[str]
        leg_proj: list[str]
        floortar: list[str]
        floortar_off: list[str]
        col_ref: list[str]
        col_ref_sec: list[str]
        col_tar: list[str]
        col_dt: list[str]

    class DeformBones(TypedBoneDict):
        skirt: list[str]

    bones: BaseRig.ToplevelBones[
        'Rig.OrgBones',
        'Rig.CtrlBones',
        'Rig.MchBones',
        'Rig.DeformBones'
    ]

    leg_orgs: list[str]
    skirt_chains: list[list[str]]
    col_sec_refs: list[list[str]]
    col_sec_dirs: list[list[Vector]]
    rig_parent_bone: str
    separate_influence: bool
    outward_axis: str
    invert_primary_roll_axis: bool
    secondary_axis: str
    invert_secondary_roll_axis: bool
    use_secondary_push: bool
    lock_push_to_roll: bool
    collide_on_z: bool
    make_deform: bool
    enable_scale: bool

    def find_org_bones(self, pose_bone: PoseBone) -> 'Rig.OrgBones':
        # Collect all child skirt bones parented under the main skirt ORG bone
        skirt_bones: list[str] = []

        def collect_children(pbone: PoseBone):
            skirt_bones.append(pbone.name)
            for child in pbone.children:
                collect_children(child)

        for child in pose_bone.children:
            collect_children(child)

        if not skirt_bones:
            self.raise_error(
                f"Skirt main bone '{pose_bone.name}' must have at least one child skirt bone chain."
            )

        return self.OrgBones(
            main=pose_bone.name,
            skirt=skirt_bones,
        )

    def _resolve_org_bone(self, bone_name: str, label: str) -> str:
        if not bone_name:
            self.raise_error(f"{label} must be set in the Skirt rig parameters.")
        if bone_name in self.obj.pose.bones:
            return bone_name
        prefixed = 'ORG-'+bone_name
        if prefixed in self.obj.pose.bones:
            return prefixed
        self.raise_error(f"{label} bone '{bone_name}' (or '{prefixed}') was not found in the armature.")

    def initialize(self):
        super().initialize()

        self.separate_influence = self.params.separate_influence
        self.outward_axis = self.params.outward_axis
        self.invert_primary_roll_axis = self.params.invert_primary_roll_axis
        self.secondary_axis = self.params.secondary_axis
        self.invert_secondary_roll_axis = self.params.invert_secondary_roll_axis
        self.use_secondary_push = self.params.use_secondary_push
        self.lock_push_to_roll = self.params.lock_push_to_roll
        self.collide_on_z = self.params.collide_on_z
        self.make_deform = self.params.make_deform
        self.enable_scale = self.params.enable_scale

        # Resolve the two leg ORG bones specified by the user
        self.leg_orgs = [
            self._resolve_org_bone(self.params.leg_bone_1, "Leg 1"),
            self._resolve_org_bone(self.params.leg_bone_2, "Leg 2"),
        ]

        # Reconstruct each skirt column chain from get_bone(self.bones.org.main).children
        main_pbone = self.get_bone(self.bones.org.main)
        self.skirt_chains = []
        for root_child in main_pbone.children:
            chain: list[str] = []
            curr = root_child
            while curr:
                chain.append(curr.name)
                if len(curr.children) > 1:
                    self.raise_error(
                        f"Skirt bone '{curr.name}' has multiple children. Each skirt column must be a single chain."
                    )
                curr = curr.children[0] if curr.children else None
            self.skirt_chains.append(chain)

    def _get_bone_side(self, bone_name: str) -> Side:
        """Detect Left/Right side from Rigify naming conventions (.L/.R, _L/_R, etc.)."""
        sides = get_name_base_and_sides(bone_name)
        if sides.side != Side.MIDDLE:
            return sides.side

        clean_name = strip_trailing_number(bone_name).lower()
        if clean_name.endswith(('.l', '_l')):
            return Side.LEFT
        if clean_name.endswith(('.r', '_r')):
            return Side.RIGHT
        return Side.MIDDLE

    def _get_chain_side(self, chain: list[str]) -> Side:
        for bone_name in chain:
            side = self._get_bone_side(bone_name)
            if side != Side.MIDDLE:
                return side
        return Side.MIDDLE

    def _is_bone_back(self, bone_name: str) -> bool:
        """Check for '.B' / '_B' postfix token (e.g., 'cloth.B.L', 'cloth.B.R', 'cloth.B')."""
        clean_name = strip_org(strip_trailing_number(bone_name))
        tokens = [t.upper() for t in re.split(r'[._]', clean_name) if t]
        return 'B' in tokens

    def _is_chain_back(self, chain: list[str]) -> bool:
        return any(self._is_bone_back(bone_name) for bone_name in chain)

    def _leg_influences_skirt(self, leg_org: str, chain: list[str]) -> bool:
        """Return True if the given leg bone should drive the given skirt chain."""
        if not self.separate_influence:
            return True

        leg_side = self._get_bone_side(leg_org)
        skirt_side = self._get_chain_side(chain)

        # Unsided legs or center/unsided skirt columns remain active for both sides
        if leg_side == Side.MIDDLE or skirt_side == Side.MIDDLE:
            return True

        return leg_side == skirt_side

    def _make_mch_bone(self, src_bone: str, new_name: str, head: Vector, tail: Vector, z_axis: Vector | None = None) -> str:
        name = self.copy_bone(src_bone, new_name, parent=False)
        eb = self.get_bone(name)
        eb.head = head.copy()
        eb.tail = tail.copy()
        eb.use_connect = False
        eb.use_deform = False
        if z_axis is not None:
            align_bone_z_axis(self.obj, name, z_axis)
        return name

    def _get_bone_axis_xy(self, edit_bone, axis_key: str, fallback: Vector) -> Vector:
        """Extract a horizontal XY unit vector from a chosen local axis of the metarig bone."""
        axis_map = {
            'Z': edit_bone.z_axis.copy(),
            '-Z': -edit_bone.z_axis.copy(),
            'X': edit_bone.x_axis.copy(),
            '-X': -edit_bone.x_axis.copy(),
        }
        raw_dir = axis_map[axis_key]
        dir_xy = Vector((raw_dir.x, raw_dir.y, 0.0))
        if dir_xy.length < 1e-4:
            return fallback.normalized()
        return dir_xy.normalized()

    def _get_primary_dir_for_chain(self, edit_bone, chain: list[str]) -> Vector:
        """Get outward horizontal primary direction; inverts on '.B' (back) chains when enabled."""
        primary_dir = self._get_bone_axis_xy(edit_bone, self.outward_axis, Vector((0.0, -1.0, 0.0)))
        if self.invert_primary_roll_axis and self._is_chain_back(chain):
            return -primary_dir
        return primary_dir

    def _get_secondary_dirs_for_chain(self, edit_bone, chain: list[str], primary_dir: Vector) -> list[Vector]:
        """Get outward horizontal secondary direction(s); inverts on '.R' (right) chains when enabled."""
        perp_fallback = Vector((-primary_dir.y, primary_dir.x, 0.0))
        base_sec = self._get_bone_axis_xy(edit_bone, self.secondary_axis, perp_fallback)
        chain_side = self._get_chain_side(chain)

        if chain_side == Side.MIDDLE:
            return [base_sec, -base_sec]
        if self.invert_secondary_roll_axis and chain_side == Side.RIGHT:
            return [-base_sec]
        return [base_sec]

    # ==========================================================================
    # 1. GENERATE BONES
    # ==========================================================================
    @stage.generate_bones
    def make_master_control(self):
        main_org = self.bones.org.main
        main_head = self.get_bone(main_org).head.copy()

        # World-aligned MCH follow bone matching 'root' orientation so WORLD Copy Rotation has zero rest jump
        self.bones.mch.follow = self._make_mch_bone(
            main_org,
            make_derived_name(main_org, 'mch', '_follow'),
            main_head,
            main_head + Vector((0.0, 0.25, 0.0)),
            Vector((0.0, 0.0, 1.0)),
        )

        self.bones.ctrl.master = self.copy_bone(
            main_org,
            make_derived_name(main_org, 'ctrl'),
            parent=False,
        )

    @stage.generate_bones
    def make_leg_mechanism_bones(self):
        mch = self.bones.mch
        mch.leg_rest = []
        mch.leg_dt = []
        mch.leg_proj = []
        mch.floortar = []
        mch.floortar_off = []

        main_org = self.bones.org.main
        world_up = Vector((0.0, 0.0, 1.0))

        for idx, leg_org in enumerate(self.leg_orgs, start=1):
            leg_eb = self.get_bone(leg_org)
            hip = leg_eb.head.copy()
            knee = leg_eb.tail.copy()

            # Prevent 0-angle singularity on LOCKED_TRACK (LOCK_Z) if leg is purely vertical
            if (Vector((knee.x, knee.y)) - Vector((hip.x, hip.y))).length < 1e-4:
                knee.y -= 0.001

            mid_thigh = hip.lerp(knee, 0.55)
            fwd_offset = Vector((0.0, -0.15, 0.0))
            prefix = f"_leg{idx}"

            # Copy leg_org directly with z_axis=None so _rest and _dt preserve exact thigh roll
            mch.leg_rest.append(
                self._make_mch_bone(leg_org, make_derived_name(main_org, 'mch', f'{prefix}_rest'), hip, knee, None)
            )
            mch.leg_dt.append(
                self._make_mch_bone(leg_org, make_derived_name(main_org, 'mch', f'{prefix}_dt'), hip, knee, None)
            )
            mch.leg_proj.append(
                self._make_mch_bone(main_org, make_derived_name(main_org, 'mch', f'{prefix}_proj'), hip, hip + fwd_offset, world_up)
            )
            mch.floortar.append(
                self._make_mch_bone(main_org, make_derived_name(main_org, 'mch', f'{prefix}_floortar'), mid_thigh, mid_thigh + fwd_offset, world_up)
            )
            mch.floortar_off.append(
                self._make_mch_bone(main_org, make_derived_name(main_org, 'mch', f'{prefix}_floortar_off'), mid_thigh, mid_thigh + fwd_offset, world_up)
            )

    @stage.generate_bones
    def make_skirt_column_bones(self):
        mch = self.bones.mch
        mch.col_ref = []
        mch.col_ref_sec = []
        mch.col_tar = []
        mch.col_dt = []

        self.col_sec_refs = []
        self.col_sec_dirs = []

        self.bones.ctrl.skirt = []
        if self.make_deform:
            self.bones.deform.skirt = []

        main_head = self.get_bone(self.bones.org.main).head.copy()
        world_up = Vector((0.0, 0.0, 1.0))

        for chain in self.skirt_chains:
            first_eb = self.get_bone(chain[0])
            last_eb = self.get_bone(chain[-1])

            waist_pos = first_eb.head.copy()
            hem_pos = last_eb.tail.copy()
            root_org = chain[0]

            # Primary outward direction (inverted on .B when invert_primary_roll_axis is enabled)
            primary_dir = self._get_primary_dir_for_chain(first_eb, chain)
            bone_z = first_eb.z_axis.copy()

            ref_head = Vector((main_head.x, main_head.y, waist_pos.z))

            mch.col_ref.append(
                self._make_mch_bone(root_org, make_derived_name(root_org, 'mch', '_ref'), ref_head, ref_head + primary_dir * 0.15, world_up)
            )

            # Secondary outward direction(s) (inverted on .R when invert_secondary_roll_axis is enabled)
            sec_dirs = self._get_secondary_dirs_for_chain(first_eb, chain, primary_dir) if self.use_secondary_push else []
            self.col_sec_dirs.append(sec_dirs)

            col_sec_ref_names: list[str] = []
            for sec_idx, sec_dir in enumerate(sec_dirs):
                suffix = '_ref_sec' if len(sec_dirs) == 1 else f'_ref_sec_{sec_idx + 1}'
                sec_ref_name = self._make_mch_bone(
                    root_org,
                    make_derived_name(root_org, 'mch', suffix),
                    ref_head,
                    ref_head + sec_dir * 0.15,
                    world_up,
                )
                mch.col_ref_sec.append(sec_ref_name)
                col_sec_ref_names.append(sec_ref_name)
            self.col_sec_refs.append(col_sec_ref_names)

            mch.col_tar.append(
                self._make_mch_bone(root_org, make_derived_name(root_org, 'mch', '_tar'), hem_pos, hem_pos + primary_dir * 0.10, world_up)
            )
            mch.col_dt.append(
                self._make_mch_bone(root_org, make_derived_name(root_org, 'mch', '_dt'), waist_pos, hem_pos, bone_z)
            )

            for org in chain:
                ctrl_name = self.copy_bone(org, make_derived_name(org, 'ctrl'), parent=False)
                self.bones.ctrl.skirt.append(ctrl_name)

                if self.make_deform:
                    def_name = self.copy_bone(org, make_derived_name(org, 'def'), parent=False, bbone=True)
                    self.bones.deform.skirt.append(def_name)

    # ==========================================================================
    # 2. PARENT BONES
    # ==========================================================================
    @stage.parent_bones
    def parent_skirt_hierarchy(self):
        self.rig_parent_bone = self.get_bone_parent(self.bones.org.main)
        master_ctrl = self.bones.ctrl.master
        mch = self.bones.mch

        # Follow MCH -> Master control -> Main ORG
        self.set_bone_parent(mch.follow, self.rig_parent_bone, use_connect=False)
        self.set_bone_parent(master_ctrl, mch.follow, use_connect=False)
        self.set_bone_parent(self.bones.org.main, master_ctrl, use_connect=False)

        # Leg mechanism chains
        for i in range(len(self.leg_orgs)):
            self.set_bone_parent(mch.leg_rest[i], master_ctrl, use_connect=False)
            self.set_bone_parent(mch.leg_dt[i], master_ctrl, use_connect=False)
            self.set_bone_parent(mch.leg_proj[i], master_ctrl, use_connect=False)
            self.set_bone_parent(mch.floortar[i], mch.leg_dt[i], use_connect=False)
            self.set_bone_parent(mch.floortar_off[i], mch.floortar[i], use_connect=False)

        # Skirt columns: MCH helpers, CTRL chains, ORG chains, and DEF chains
        org_to_ctrl = dict(zip(self.bones.org.skirt, self.bones.ctrl.skirt))
        org_to_def = dict(zip(self.bones.org.skirt, self.bones.deform.skirt)) if self.make_deform else {}

        for col_idx, chain in enumerate(self.skirt_chains):
            self.set_bone_parent(mch.col_ref[col_idx], master_ctrl, use_connect=False)
            for sec_ref in self.col_sec_refs[col_idx]:
                self.set_bone_parent(sec_ref, master_ctrl, use_connect=False)
            self.set_bone_parent(mch.col_tar[col_idx], master_ctrl, use_connect=False)
            self.set_bone_parent(mch.col_dt[col_idx], master_ctrl, use_connect=False)

            prev_ctrl = mch.col_dt[col_idx]
            prev_def = None

            for seg_idx, org in enumerate(chain):
                ctrl = org_to_ctrl[org]
                use_conn = self.get_bone(org).use_connect if seg_idx > 0 else False

                self.set_bone_parent(ctrl, prev_ctrl, use_connect=use_conn)
                self.set_bone_parent(org, ctrl, use_connect=False)
                prev_ctrl = ctrl

                if self.make_deform:
                    deform = org_to_def[org]
                    if seg_idx == 0:
                        if hasattr(self, 'clean_def_hierarchy'):
                            self.clean_def_hierarchy(deform)
                        else:
                            self.set_bone_parent(deform, self.rig_parent_bone, use_connect=False)
                    else:
                        self.set_bone_parent(deform, prev_def, use_connect=use_conn)
                    prev_def = deform

    # ==========================================================================
    # 3. CONFIGURE BONES & UI PANEL
    # ==========================================================================
    @stage.configure_bones
    def configure_master_properties(self):
        master_ctrl = self.bones.ctrl.master
        master_pbone = self.get_bone(master_ctrl)

        self.copy_bone_properties(self.bones.org.main, master_ctrl)

        master_pbone["skirt_follow"] = self.params.default_skirt_follow
        rna_idprop_ui_create(
            master_pbone, "skirt_follow",
            default=self.params.default_skirt_follow, min=0.0, max=1.0, soft_min=0.0, soft_max=1.0,
            description="Follow torso X/Y tilt (0 = hang down under gravity while keeping torso Z rotation, 1 = full torso rotation)"
        )

        master_pbone["collide"] = 1.0
        rna_idprop_ui_create(
            master_pbone, "collide",
            default=1.0, min=0.0, max=1.0, soft_min=0.0, soft_max=1.0,
            description="Global skirt-leg collision toggle"
        )


        master_pbone["collide_spread"] = self.params.default_collide_spread
        rna_idprop_ui_create(
            master_pbone, "collide_spread",
            default=self.params.default_collide_spread, min=0.0, max=2.0, soft_min=0.0, soft_max=2.0,
            description="Falloff spread width across adjacent skirt columns"
        )

        master_pbone["collide_dist"] = self.params.default_collide_dist
        rna_idprop_ui_create(
            master_pbone, "collide_dist",
            default=self.params.default_collide_dist, min=0.0, max=2.0, soft_min=0.0, soft_max=2.0,
            description="Collision push-out distance along local Y"
        )

        master_pbone["secondary_push"] = self.params.default_secondary_push
        rna_idprop_ui_create(
            master_pbone, "secondary_push",
            default=self.params.default_secondary_push, min=0.0, max=2.0, soft_min=0.0, soft_max=2.0,
            description="Secondary axis collision push multiplier"
        )

        master_pbone["rot_falloff"] = 0.05
        rna_idprop_ui_create(
            master_pbone, "rot_falloff",
            default=0.05, min=0.0, max=1.0, soft_min=0.0, soft_max=1.0,
            description="Minimum baseline offset at rest"
        )

        master_pbone["collide_threshold"] = self.params.default_collide_threshold
        rna_idprop_ui_create(
            master_pbone, "collide_threshold",
            default=self.params.default_collide_threshold, min=0.0, max=1.5708, soft_min=0.0, soft_max=1.5708,
            subtype='ANGLE',
            description="Minimum leg rotation angle before Locked Track and Floor constraints ramp up to 1.0"
        )

        master_pbone["collide_full_angle"] = self.params.default_collide_full_angle
        rna_idprop_ui_create(
            master_pbone, "collide_full_angle",
            default=self.params.default_collide_full_angle, min=0.0, max=1.5708, soft_min=0.0, soft_max=1.5708,
            subtype='ANGLE',
            description="Leg rotation angle at which Locked Track and Floor constraints reach 1.0 influence"
        )

        # Expose skirt follow & collision sliders in Rigify's N-panel UI
        ctrls = [master_ctrl] + self.bones.ctrl.skirt
        panel = self.script.panel_with_selected_check(self, ctrls)
        panel.custom_prop(master_ctrl, "skirt_follow", text="Skirt Follow", slider=True)
        panel.custom_prop(master_ctrl, "collide", text="Skirt Collide", slider=True)
        panel.custom_prop(master_ctrl, "collide_spread", text="Collide Spread", slider=True)
        panel.custom_prop(master_ctrl, "collide_dist", text="Collide Distance", slider=True)
        panel.custom_prop(master_ctrl, "secondary_push", text="Secondary Axis Push", slider=True)
        panel.custom_prop(master_ctrl, "rot_falloff", text="Rotation Falloff", slider=True)
        panel.custom_prop(master_ctrl, "collide_threshold", text="Activation Threshold", slider=True)
        panel.custom_prop(master_ctrl, "collide_full_angle", text="Activation Threshold (Angle)", slider=True)

        for org, ctrl in zip(self.bones.org.skirt, self.bones.ctrl.skirt):
            self.copy_bone_properties(org, ctrl)

    # ==========================================================================
    # 4. RIG BONES (CONSTRAINTS & DRIVERS)
    # ==========================================================================
    @stage.rig_bones
    def rig_skirt_mechanisms(self):
        master_ctrl = self.bones.ctrl.master
        mch = self.bones.mch

        # --- Gravity / Root X-Y Copy Rotation (preserves torso Z rotation) ---
        root_bone = getattr(self.generator, 'root_bone', 'root') or 'root'
        if root_bone in self.obj.pose.bones:
            con_follow = self.make_constraint(
                mch.follow, 'COPY_ROTATION', root_bone,
                name="Copy Root Rotation (Gravity)",
                use_xyz=(True, True, False),
                euler_order='XYZ',
                space='WORLD',
            )
            self.make_driver(
                con_follow, 'influence',
                variables=[(master_ctrl, 'skirt_follow')],
                polynomial=[1.0, -1.0],
            )

        # --- Leg projection constraints & offset drivers ---
        for i, leg_org in enumerate(self.leg_orgs):
            self.make_constraint(
                mch.leg_dt[i], 'DAMPED_TRACK', leg_org,
                name="Damped Track", head_tail=1.0, track_axis='TRACK_Y'
            )

            cns_proj = self.make_constraint(
                mch.leg_proj[i], 'LOCKED_TRACK', mch.leg_dt[i],
                name="Locked Track", head_tail=1.0, track_axis='TRACK_Y', lock_axis='LOCK_Z'
            )
            # Ramp LOCKED_TRACK influence from 0 -> 1 once leg rotation exceeds collide_threshold
            fcurve_proj = cns_proj.driver_add("influence")
            drv_proj = fcurve_proj.driver
            drv_proj.type = 'SCRIPTED'
            drv_proj.expression = "min(1.0, max(0.0, (leg_rot - thresh) / max(0.0001, full_ang - thresh)))"
            add_rot_diff_var(drv_proj, "leg_rot", self.obj, mch.leg_rest[i], leg_org)
            add_single_prop_var(drv_proj, "thresh", self.obj, f'pose.bones["{master_ctrl}"]["collide_threshold"]')
            add_single_prop_var(drv_proj, "full_ang", self.obj, f'pose.bones["{master_ctrl}"]["collide_full_angle"]')
            self.make_constraint(
                mch.floortar[i], 'COPY_ROTATION', mch.leg_proj[i],
                name="Copy Rotation", target_space='LOCAL', owner_space='LOCAL'
            )

            off_pbone = self.get_bone(mch.floortar_off[i])
            fcurve_off = off_pbone.driver_add("location", 1)
            drv_off = fcurve_off.driver
            drv_off.type = 'SCRIPTED'
            drv_off.expression = "dist * (min(1, rot_diff * 2) + rot_falloff)"

            add_single_prop_var(drv_off, "dist", self.obj, f'pose.bones["{master_ctrl}"]["collide_dist"]')
            add_single_prop_var(drv_off, "rot_falloff", self.obj, f'pose.bones["{master_ctrl}"]["rot_falloff"]')
            add_rot_diff_var(drv_off, "rot_diff", self.obj, mch.leg_rest[i], leg_org)

        # --- Skirt column tracking, floor constraints & angular falloff drivers ---
        for col_idx, chain in enumerate(self.skirt_chains):
            col_ref_name = mch.col_ref[col_idx]
            col_tar_name = mch.col_tar[col_idx]
            col_dt_name = mch.col_dt[col_idx]
            sec_refs = self.col_sec_refs[col_idx]
            sec_dirs = self.col_sec_dirs[col_idx]

            self.make_constraint(
                col_dt_name, 'DAMPED_TRACK', col_tar_name,
                name="Damped Track", head_tail=0.0, track_axis='TRACK_Y'
            )

            for leg_idx, leg_org in enumerate(self.leg_orgs):
                if not self._leg_influences_skirt(leg_org, chain):
                    continue

                floortar_off_name = mch.floortar_off[leg_idx]
                leg_proj_name = mch.leg_proj[leg_idx]
                leg_rest_name = mch.leg_rest[leg_idx]

                # 1. Primary axis push
                floor_types = [('FLOOR_Y', f"Floor_Y_leg{leg_idx + 1}")]
                if self.collide_on_z:
                    floor_types.append(('FLOOR_NEGATIVE_Z', f"Floor_NegZ_leg{leg_idx + 1}"))

                for floor_loc, cns_name in floor_types:
                    cns_flr = self.make_constraint(
                        col_tar_name, 'FLOOR', floortar_off_name,
                        name=cns_name,
                        floor_location=floor_loc,
                        use_rotation=True,
                        target_space='WORLD',
                        owner_space='WORLD',
                    )

                    fcurve_inf = cns_flr.driver_add("influence")
                    drv_inf = fcurve_inf.driver
                    drv_inf.type = 'SCRIPTED'
                    drv_inf.expression = "(1 - (rot_diff * (2 - falloff))) * col * min(1.0, max(0.0, (leg_rot - thresh) / max(0.0001, full_ang - thresh)))"

                    add_single_prop_var(drv_inf, "col", self.obj, f'pose.bones["{master_ctrl}"]["collide"]')
                    add_single_prop_var(drv_inf, "falloff", self.obj, f'pose.bones["{master_ctrl}"]["collide_spread"]')
                    add_single_prop_var(drv_inf, "thresh", self.obj, f'pose.bones["{master_ctrl}"]["collide_threshold"]')
                    add_single_prop_var(drv_inf, "full_ang", self.obj, f'pose.bones["{master_ctrl}"]["collide_full_angle"]')
                    add_rot_diff_var(drv_inf, "rot_diff", self.obj, col_ref_name, leg_proj_name)
                    add_rot_diff_var(drv_inf, "leg_rot", self.obj, leg_rest_name, leg_org)

                # 2. Secondary axis push
                for sec_idx, sec_ref_name in enumerate(sec_refs):
                    sec_cns_name = (
                        f"Floor_Y_sec_leg{leg_idx + 1}"
                        if len(sec_refs) == 1
                        else f"Floor_Y_sec{sec_idx + 1}_leg{leg_idx + 1}"
                    )
                    cns_sec = self.make_constraint(
                        col_tar_name, 'FLOOR', floortar_off_name,
                        name=sec_cns_name,
                        floor_location='FLOOR_Y',
                        use_rotation=True,
                        target_space='WORLD',
                        owner_space='WORLD',
                    )

                    fcurve_sec = cns_sec.driver_add("influence")
                    drv_sec = fcurve_sec.driver
                    drv_sec.type = 'SCRIPTED'
                    drv_sec.expression = "(1 - (rot_diff * (2 - falloff))) * col * sec_push * min(1.0, max(0.0, (leg_rot - thresh) / max(0.0001, full_ang - thresh)))"

                    add_single_prop_var(drv_sec, "col", self.obj, f'pose.bones["{master_ctrl}"]["collide"]')
                    add_single_prop_var(drv_sec, "falloff", self.obj, f'pose.bones["{master_ctrl}"]["collide_spread"]')
                    add_single_prop_var(drv_sec, "sec_push", self.obj, f'pose.bones["{master_ctrl}"]["secondary_push"]')
                    add_single_prop_var(drv_sec, "thresh", self.obj, f'pose.bones["{master_ctrl}"]["collide_threshold"]')
                    add_single_prop_var(drv_sec, "full_ang", self.obj, f'pose.bones["{master_ctrl}"]["collide_full_angle"]')
                    add_rot_diff_var(drv_sec, "rot_diff", self.obj, sec_ref_name, leg_proj_name)
                    add_rot_diff_var(drv_sec, "leg_rot", self.obj, leg_rest_name, leg_org)

            # Restrict displacement strictly to outward primary (+Y local) and outward secondary (+/-X local)
            if self.lock_push_to_roll:
                col_tar_x_axis = self.get_bone(col_tar_name).bone.x_axis.copy()
                col_tar_x_xy = Vector((col_tar_x_axis.x, col_tar_x_axis.y, 0.0))

                if not sec_dirs or col_tar_x_xy.length < 1e-4:
                    use_min_x, use_max_x, min_x, max_x = True, True, 0.0, 0.0
                elif len(sec_dirs) == 1:
                    dot = sec_dirs[0].dot(col_tar_x_xy.normalized())
                    if dot < -1e-4:
                        use_min_x, use_max_x, min_x, max_x = False, True, 0.0, 0.0
                    elif dot > 1e-4:
                        use_min_x, use_max_x, min_x, max_x = True, False, 0.0, 0.0
                    else:
                        use_min_x, use_max_x, min_x, max_x = True, True, 0.0, 0.0
                else:
                    use_min_x, use_max_x, min_x, max_x = False, False, 0.0, 0.0

                self.make_constraint(
                    col_tar_name, 'LIMIT_LOCATION',
                    name="Limit Push To Roll Dirs",
                    use_min_x=use_min_x, use_max_x=use_max_x, min_x=min_x, max_x=max_x,
                    use_min_y=True, use_max_y=False, min_y=0.0, max_y=0.0,
                    use_min_z=True, use_max_z=(not self.collide_on_z), min_z=0.0, max_z=0.0,
                    owner_space='LOCAL',
                )

        # --- Deform bone constraints ---
        if self.make_deform:
            for org, deform in zip(self.bones.org.skirt, self.bones.deform.skirt):
                if self.enable_scale:
                    self.make_constraint(deform, 'COPY_TRANSFORMS', org)
                else:
                    self.make_constraint(deform, 'COPY_LOCATION', org)
                    self.make_constraint(deform, 'COPY_ROTATION', org)

    # ==========================================================================
    # 5. GENERATE WIDGETS
    # ==========================================================================
    @stage.generate_widgets
    def make_skirt_widgets(self):
        create_circle_widget(self.obj, self.bones.ctrl.master, radius=1.0, head_tail=0.0)
        for ctrl in self.bones.ctrl.skirt:
            create_limb_widget(self.obj, ctrl)

    # ==========================================================================
    # 6. RIGIFY METARIG PARAMETERS & UI
    # ==========================================================================
    @classmethod
    def add_parameters(cls, params):
        params.leg_bone_1 = bpy.props.StringProperty(
            name="Leg 1",
            default="",
            description="First leg bone (e.g. thigh.L) that pushes the skirt"
        )
        params.leg_bone_2 = bpy.props.StringProperty(
            name="Leg 2",
            default="",
            description="Second leg bone (e.g. thigh.R) that pushes the skirt"
        )
        params.separate_influence = bpy.props.BoolProperty(
            name="Separate Side Influence",
            default=True,
            description="When enabled, .L leg bones only push .L skirt bones and .R leg bones only push .R skirt bones (center/unsided skirt bones are influenced by both)"
        )
        params.default_skirt_follow = bpy.props.FloatProperty(
            name="Skirt Follow",
            default=0.0,
            min=0.0,
            max=1.0,
            subtype='FACTOR',
            description="Initial Skirt Follow value (0 = hang down under gravity while copying Z rotation from torso, 1 = follow torso fully)"
        )
        params.default_collide_threshold = bpy.props.FloatProperty(
            name="Activation Threshold",
            default=0.02,
            min=0.0,
            max=1.5708,
            subtype='ANGLE',
            description="Minimum leg rotation angle (ROTATION_DIFF) before Locked Track and Floor constraints smoothly ramp up to 1.0"
        )
        params.outward_axis = bpy.props.EnumProperty(
            items=ROLL_AXIS_ITEMS,
            name="Primary Roll Axis",
            default='Z',
            description="Primary local bone axis (from metarig roll) that pushes the skirt outward"
        )
        params.invert_primary_roll_axis = bpy.props.BoolProperty(
            name="Invert Primary (.B)",
            default=False,
            description="Invert the primary roll axis on '.B' (back) skirt bones"
        )
        params.secondary_axis = bpy.props.EnumProperty(
            items=ROLL_AXIS_ITEMS,
            name="Secondary Roll Axis",
            default='X',
            description="Secondary local bone axis (from metarig roll) for sideways push"
        )
        params.invert_secondary_roll_axis = bpy.props.BoolProperty(
            name="Invert Secondary (.R)",
            default=False,
            description="Invert the secondary roll axis on '.R' (right) skirt bones"
        )
        params.use_secondary_push = bpy.props.BoolProperty(
            name="Enable Secondary Axis Push",
            default=True,
            description="Also push skirt bones when the leg swings toward the secondary axis"
        )
        params.lock_push_to_roll = bpy.props.BoolProperty(
            name="Lock Push to Outward Roll",
            default=True,
            description="Prevent skirt bones from displacing inward across the body"
        )
        params.collide_on_z = bpy.props.BoolProperty(
            name="High-Angle Z Collision",
            default=True,
            description="Add FLOOR_NEGATIVE_Z constraint for high-angle leg raises"
        )
        params.default_collide_dist = bpy.props.FloatProperty(
            name="Collide Distance",
            default=0.22,
            min=0.0,
            max=2.0,
            description="Initial push-out distance along local Y on the master controller"
        )
        params.default_collide_spread = bpy.props.FloatProperty(
            name="Collide Spread",
            default=1.0,
            min=0.0,
            max=2.0,
            description="Initial falloff spread width across adjacent skirt columns"
        )
        params.default_secondary_push = bpy.props.FloatProperty(
            name="Secondary Push",
            default=1.0,
            min=0.0,
            max=2.0,
            description="Initial multiplier for secondary axis displacement"
        )
        params.make_deform = bpy.props.BoolProperty(
            name="Deform Bones",
            default=True,
            description="Create DEF bones for the skirt chains"
        )
        params.enable_scale = bpy.props.BoolProperty(
            name="Scale",
            default=True,
            description="Deformation bones will inherit the scale of their ORG bones"
        )
        params.default_collide_full_angle = bpy.props.FloatProperty(
            name="Activation Threshold (Angle)",
            default=0.10,
            min=0.0,
            max=1.5708,
            subtype='ANGLE',
            description="Leg rotation angle (ROTATION_DIFF) where Locked Track and Floor constraints reach 1.0 influence"
        )

    @classmethod
    def parameters_ui(cls, layout, params):
        arm = bpy.context.object.data
        layout.prop_search(params, "leg_bone_1", arm, "bones", text="Leg 1")
        layout.prop_search(params, "leg_bone_2", arm, "bones", text="Leg 2")
        layout.prop(params, "separate_influence")
        layout.prop(params, "outward_axis")
        layout.prop(params, "invert_primary_roll_axis")
        layout.prop(params, "use_secondary_push")
        if params.use_secondary_push:
            layout.prop(params, "secondary_axis")
            layout.prop(params, "invert_secondary_roll_axis")
        layout.prop(params, "lock_push_to_roll")
        layout.prop(params, "collide_on_z")
        layout.prop(params, "make_deform")
        layout.prop(params, "enable_scale")
        #defaults
        layout.label(text="Default Settings")
        layout.prop(params, "default_collide_spread")
        layout.prop(params, "default_collide_dist")
        if params.use_secondary_push:
            layout.prop(params, "default_secondary_push")
        layout.prop(params, "default_skirt_follow", slider=True)
        layout.prop(params, "default_collide_threshold", slider=True)
        layout.prop(params, "default_collide_full_angle", slider=True)
        
