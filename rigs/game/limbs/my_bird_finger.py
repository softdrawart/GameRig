# SPDX-FileCopyrightText: 2014-2022 Blender Foundation
#
# SPDX-License-Identifier: GPL-2.0-or-later

import bpy

from itertools import count
from typing import Optional

from rigify.utils.bones import align_chain_x_axis, align_bone_orientation
from rigify.base_rig import stage
from rigify.utils.widgets_basic import create_circle_widget
from rigify.utils.widgets import create_widget, layout_widget_dropdown, create_registered_widget
from ...chain_rigs import TweakChainRig
from rigify.utils.layers import ControlLayersOption
from rigify.utils.naming import make_derived_name, strip_org
from rigify.utils.misc import map_list
from rigify.rigs.basic.raw_copy import RelinkConstraintsMixin
from rigify.rigs.limbs.simple_tentacle import Rig as old_simple_tentacle


class Rig(TweakChainRig, RelinkConstraintsMixin):
    copy_rotation_axes: tuple[bool, bool, bool]
    automate: bool
    separate_rotation: bool
    separate_rotation_axes: tuple[bool, bool, bool]
    prop_bone: str
    min_chain_length = 1
    create_ctrl: bool

    class CtrlBones(TweakChainRig.CtrlBones):
        master: str

    class MchBones(TweakChainRig.MchBones):
        rot: str
        bend: list[str]

    bones: TweakChainRig.ToplevelBones[
        list[str],
        'Rig.CtrlBones',
        'Rig.MchBones',
        list[str]
    ]

    def initialize(self):
        super().initialize()
        self.enable_scale = self.params.enable_scale
        self.relink = self.params.relink_constraints

    def prepare_bones(self):
        if self.params.bend_rotation_axis == 'automatic':
            align_chain_x_axis(self.obj, self.bones.org)

    @stage.generate_bones
    def make_master_control(self):
        orgs = self.bones.org
        name = self.copy_bone(
            orgs[0], make_derived_name(orgs[0], 'ctrl', '_master'), parent=True,
        )
        self.bones.ctrl.master = name

        first_bone = self.get_bone(orgs[0])
        last_bone = self.get_bone(orgs[-1])
        master_bone = self.get_bone(name)
        assert first_bone is not None and last_bone is not None and master_bone is not None
        master_bone.length += (last_bone.tail - first_bone.head).length * 1.25

    @stage.configure_bones
    def configure_master_control(self):
        master = self.bones.ctrl.master
        self.copy_bone_properties(self.bones.org[0], master, props=False, widget=False)
        bone = self.get_bone(master)
        assert bone is not None
        bone.lock_scale = (True, False, True)

    @stage.generate_widgets
    def make_master_control_widget(self):
        master = self.bones.ctrl.master
        widget = create_widget(self.obj, master)

        if widget is not None:
            verts = [(0, 0, 0), (0, 1, 0), (0.05, 1, 0), (0.05, 1.1, 0),
                     (-0.05, 1.1, 0), (-0.05, 1, 0)]
            if 'Z' in self.params.bend_rotation_axis:
                verts = [(z, y, x) for x, y, z in verts]
            edges = [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 1)]
            widget.data.from_pydata(verts, edges, [])
            widget.data.update()

    
    def rig_deform_bone(self, i, deform, org):
        if self.enable_scale:
            self.make_constraint(deform, 'COPY_TRANSFORMS', org)
        else:
            self.make_constraint(deform, 'COPY_LOCATION', org)
            self.make_constraint(deform, 'COPY_ROTATION', org)

    
    def make_control_widget(self, i: int, ctrl: str):
        create_registered_widget(self.obj, ctrl, self.params.fk_widget, radius=0.3, head_tail=0.5)
    ##############################
    # ORG chain

    # Parent
    
    @stage.parent_bones
    def parent_control_chain(self):
        for ctrl, bend in zip(self.bones.ctrl.fk, self.bones.mch.bend):
            self.set_bone_parent(ctrl, bend)

        if self.relink:
            self.relink_bone_parent(self.bones.ctrl.master)

    # Configure
    @stage.configure_bones
    def configure_tweak_chain(self):
        super().configure_tweak_chain()

        ControlLayersOption.TWEAK.assign(self.params, self.obj, self.bones.ctrl.tweak)

    def configure_tweak_bone(self, i, tweak):
        super().configure_tweak_bone(i, tweak)

        # Backward compatibility
        self.get_bone(tweak).rotation_mode = 'QUATERNION'

    
    ##############################
    #ORG bones RIG
    @stage.rig_bones
    def rig_org_chain(self):
        tweaks = self.bones.ctrl.tweak
        for args in zip(count(0), self.bones.org, tweaks, tweaks[1:]):
            self.rig_org_bone_tweak(*args)
        

    def rig_org_bone_ctrl(self, i: int, org: str, ctrl: str):
        self.make_constraint(org, 'COPY_TRANSFORMS', ctrl)

    def rig_org_bone_tweak(self, i: int, org: str, tweak: str, next_tweak: Optional[str]):
            if i == 0:
                self.make_constraint(org, 'COPY_LOCATION', tweak)
            if self.enable_scale:
                self.make_constraint(org, 'COPY_SCALE', tweak)
            if next_tweak:
                self.make_constraint(org, 'DAMPED_TRACK', next_tweak)

    ##############################
    # Master-driven bend chain

    @stage.generate_bones
    def make_mch_bend_chain(self):
        self.bones.mch.bend = map_list(self.make_mch_bend_bone, self.bones.org)

    def make_mch_bend_bone(self, org: str):
        return self.copy_bone(
            org, make_derived_name(org, 'mch', '_drv'), inherit_scale=True, scale=0.3,
        )

    @stage.parent_bones
    def parent_mch_bend_chain(self):
        controls = self.bones.ctrl.fk
        parents = [self.rig_parent_bone] + controls
        for bend, parent in zip(self.bones.mch.bend, parents):
            self.set_bone_parent(bend, parent)

        if self.relink:
            self.relink_bone_parent(self.bones.mch.bend[0])

    axis_options = {
        "automatic": {"axis": 0, "expr": '(1-sy)*pi'},
        "X": {"axis": 0, "expr": '(1-sy)*pi'},
        "-X": {"axis": 0, "expr": '-((1-sy)*pi)'},
        "Y": {"axis": 1, "expr": '(1-sy)*pi'},
        "-Y": {"axis": 1, "expr": '-((1-sy)*pi)'},
        "Z": {"axis": 2, "expr": '(1-sy)*pi'},
        "-Z": {"axis": 2, "expr": '-((1-sy)*pi)'},
    }

    @stage.rig_bones
    def rig_mch_bend_chain(self):
        for index, bend in enumerate(self.bones.mch.bend):
            master = self.bones.ctrl.master
            if index == 0:
                self.make_constraint(bend, 'COPY_LOCATION', master)
                self.make_constraint(bend, 'COPY_ROTATION', master, space='LOCAL')
                continue

            options = self.axis_options[self.params.bend_rotation_axis]
            bone = self.get_bone(bend)
            assert bone is not None
            bone.rotation_mode = 'YZX'
            self.make_driver(
                bone, 'rotation_euler', index=options['axis'],
                expression=options['expr'],
                variables={'sy': (master, '.scale.y')},
            )

    @stage.parent_bones
    def parent_tweak_chain(self):
            ctrl = self.bones.ctrl
            for tweak, main in zip(ctrl.tweak, ctrl.fk + ctrl.fk[-1:]):
                if tweak == ctrl.tweak[0]:
                    self.set_bone_parent(tweak, self.rig_parent_bone)
                else:
                    self.set_bone_parent(tweak, main)

    @classmethod
    def add_parameters(cls, params):
        """ Add the parameters of this rig type to the
            RigifyParameters PropertyGroup
        """

        axis_items = [
            ('automatic', 'Automatic', ''),
            ('X', 'X manual', ''), ('Y', 'Y manual', ''), ('Z', 'Z manual', ''),
            ('-X', '-X manual', ''), ('-Y', '-Y manual', ''), ('-Z', '-Z manual', ''),
        ]
        params.bend_rotation_axis = bpy.props.EnumProperty(
            items=axis_items,
            name="Bend Rotation Axis",
            default='automatic',
        )
        
        ControlLayersOption.TWEAK.add_parameters(params)

        params.fk_widget = bpy.props.StringProperty(
            name='widget fk select',
            description='select fk widget',
            default='circle'
        )

        cls.add_relink_constraints_params(params)
        
    @classmethod
    def parameters_ui(cls, layout, params):
        """ Create the ui for the rig parameters.
        """

        row = layout.row()
        row.label(text="Bend rotation axis:")
        row.prop(params, "bend_rotation_axis", text="")
        
        layout_widget_dropdown(layout, params, 'fk_widget')
        ControlLayersOption.TWEAK.parameters_ui(layout, params)
        #relink to extra ctrl
        cls.add_relink_constraints_ui(layout, params)

        r = layout.row()
        r.prop(params, "enable_scale")

def create_sample(obj):  # noqa
    # generated by rigify.utils.write_metarig
    bpy.ops.object.mode_set(mode='EDIT')
    arm = obj.data

    bones = {}

    bone = arm.edit_bones.new('hair.01.L')
    bone.head = 0.0795, 0.0460, 0.9797
    bone.tail = 0.0774, 0.0065, 0.9102
    bone.roll = -2.9969
    bone.use_connect = False
    bones['hair.01.L'] = bone.name
    bone = arm.edit_bones.new('hair.02.L')
    bone.head = 0.0774, 0.0065, 0.9102
    bone.tail = 0.0715, -0.0478, 0.8298
    bone.roll = -2.9349
    bone.use_connect = True
    bone.parent = arm.edit_bones[bones['hair.01.L']]
    bones['hair.02.L'] = bone.name
    bone = arm.edit_bones.new('hair.03.L')
    bone.head = 0.0715, -0.0478, 0.8298
    bone.tail = 0.0690, -0.0848, 0.7587
    bone.roll = -2.9875
    bone.use_connect = True
    bone.parent = arm.edit_bones[bones['hair.02.L']]
    bones['hair.03.L'] = bone.name

    bpy.ops.object.mode_set(mode='OBJECT')
    pbone = obj.pose.bones[bones['hair.01.L']]
    pbone.rigify_type = 'game.limbs.my_bird_finger'
    pbone.lock_location = (False, False, False)
    pbone.lock_rotation = (False, False, False)
    pbone.lock_rotation_w = False
    pbone.lock_scale = (False, False, False)
    pbone.rotation_mode = 'QUATERNION'
    try:
        pbone.rigify_parameters.separate_rotation = True
    except AttributeError:
        pass
    try:
        pbone.rigify_parameters.fk_widget = 'limb'
    except AttributeError:
        pass
    try:
        pbone.rigify_parameters.tweak_layers_extra = False
    except AttributeError:
        pass
    try:
        pbone.rigify_parameters.relink_constraints = True
    except AttributeError:
        pass
    try:
        pbone.rigify_parameters.parent_bone = 'ORG-spine.003'
    except AttributeError:
        pass
    pbone = obj.pose.bones[bones['hair.02.L']]
    pbone.rigify_type = ''
    pbone.lock_location = (False, False, False)
    pbone.lock_rotation = (False, False, False)
    pbone.lock_rotation_w = False
    pbone.lock_scale = (False, False, False)
    pbone.rotation_mode = 'QUATERNION'
    pbone = obj.pose.bones[bones['hair.03.L']]
    pbone.rigify_type = ''
    pbone.lock_location = (False, False, False)
    pbone.lock_rotation = (False, False, False)
    pbone.lock_rotation_w = False
    pbone.lock_scale = (False, False, False)
    pbone.rotation_mode = 'QUATERNION'

    bpy.ops.object.mode_set(mode='EDIT')
    for bone in arm.edit_bones:
        bone.select = False
        bone.select_head = False
        bone.select_tail = False
    for b in bones:
        bone = arm.edit_bones[bones[b]]
        bone.select = True
        bone.select_head = True
        bone.select_tail = True
        bone.bbone_x = bone.bbone_z = bone.length * 0.05
        arm.edit_bones.active = bone
        if bcoll := arm.collections.active:
            bcoll.assign(bone)

    return bones
