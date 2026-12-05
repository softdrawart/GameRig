import bpy
from rigify.utils.rig import is_rig_base_bone
#from rigify.rigs.limbs.limb_rigs import BaseLimbRig
from .limb_rigs import BaseLimbRig as myBasicLimbRig
from mathutils import Matrix, Vector
import math
from rigify.utils.widgets import adjust_widget_transform_mesh, create_registered_widget
from rigify.utils.bones import align_chain_x_axis, align_bone_x_axis, align_bone_z_axis, put_bone
from rigify.utils.misc import matrix_from_axis_roll, matrix_from_axis_pair
from rigify.rigs.widgets import create_ball_socket_widget, create_foot_widget
from rigify.utils.naming import make_derived_name
from rigify.base_rig import stage
from rigify.utils.bones import align_bone_orientation


class Rig(myBasicLimbRig):
    """Basic 3 bones limb rig with a single IK system."""

    class CtrlBones(myBasicLimbRig.CtrlBones):
         extra_ik: str
         roll: str
    class MchBones(myBasicLimbRig.MchBones):
         extra_ik: str
         roll: str

    bones: myBasicLimbRig.ToplevelBones[
         'myBasicLimbRig.OrgBones',
         'Rig.CtrlBones',
         'Rig.MchBones',
         list[str]
    ]

    def find_org_bones(self, bone):
        bones = super().find_org_bones(bone)
        if self.params.roll_pivot_bone:
            for b in self.get_bone(bones.main[2]).bone.children:
                if not b.use_connect and not b.children and not is_rig_base_bone(self.obj, b.name):
                    bones.roll = b.name
                    break
            if bones.roll is None:
                self.raise_error("Roll control bone not found but pivot is set.")
        return bones

    def prepare_bones(self):
            orgs = self.bones.org.main
            foot = self.get_bone(orgs[2])
    
            ik_y_axis = (0, 1, 0)
            foot_y_axis = -self.vector_without_z(foot.y_axis)
            foot_x = foot_y_axis.cross((0, 0, 1))
    
            if self.params.rotation_axis == 'automatic':
                align_chain_x_axis(self.obj, orgs[0:2])
    
                # Orient foot and toe
                align_bone_x_axis(self.obj, orgs[2], foot_x)
    
                align_bone_x_axis(self.obj, self.bones.org.heel, Vector((0, 0, 1)))
    
            elif self.params.auto_align_extremity:
                if self.main_axis == 'x':
                    align_bone_x_axis(self.obj, orgs[2], foot_x)
                else:
                    align_bone_z_axis(self.obj, orgs[2], foot_x)
    
            else:
                ik_y_axis = foot_y_axis
    
            # Orientation of the IK main and roll control bones
            self.ik_matrix = matrix_from_axis_roll(ik_y_axis, 0)
            self.roll_matrix = matrix_from_axis_pair(ik_y_axis, foot_x, self.main_axis)

    #extra control bone
    def make_ik_control_bone(self, orgs):
            name = self.copy_bone(orgs[2], make_derived_name(orgs[2], 'ctrl', '_ik'))
            put_bone(self.obj, name, None, matrix=self.ik_matrix)
            #add extra controller parented to main controller
            self.bones.ctrl.extra_ik = extra = self.copy_bone(orgs[2], make_derived_name(orgs[2], 'ctrl', '_extra_ik'))
            put_bone(self.obj, extra, None, matrix=self.ik_matrix)
            return name
    def get_ik_input_bone(self):
        return self.bones.ctrl.extra_ik
    @stage.parent_bones
    def parent_extra_bone(self):
        if self.bones.mch.roll:
            self.set_bone_parent(self.bones.ctrl.extra_ik, self.bones.mch.roll)
            self.set_bone_parent(self.bones.mch.roll, self.bones.ctrl.ik)
            self.set_bone_parent(self.bones.ctrl.roll, self.bones.ctrl.ik)
        else:
            self.set_bone_parent(self.bones.ctrl.extra_ik, self.bones.ctrl.ik)
    @stage.configure_bones
    def create_widgets(self):
        create_registered_widget(self.obj, self.bones.ctrl.extra_ik, 'cube', radius=0.3, head_tail=0.5)

    #extra MCH bones
    @stage.generate_bones
    def make_extra_mch_bone(self):
        # Create an extra MCH bone for the IK system
        orgs = self.bones.org.main
        name = self.copy_bone(orgs[2], make_derived_name(orgs[2], 'mch', '_extra_ik'))
        self.bones.mch.extra_ik = name
    @stage.parent_bones
    def parent_extra_mch_bone(self):
        self.set_bone_parent(self.bones.mch.extra_ik, self.bones.ctrl.ik)
    @stage.configure_bones
    def configure_extra_mch_bone(self):
        #constraint mch bone to ORG bone with driver for IK FK switch
        mch = self.bones.mch.extra_ik
        fk = self.bones.ctrl.fk[-1]
        con = self.make_constraint(mch, 'COPY_TRANSFORMS', fk)
        self.make_driver(con, 'influence',
                            variables=[(self.prop_bone, 'IK_FK')])

    def make_ik_ctrl_widget(self, ctrl):
        # Create the basic foot widget mesh
        obj = create_foot_widget(self.obj, ctrl)

        ctrl_pbone = self.get_bone(ctrl)
        org_bone = self.get_bone(self.bones.org.main[-1]) 
        shape_pbone = ctrl_pbone.custom_shape_transform or ctrl_pbone

        offset_vector = org_bone.tail - shape_pbone.head
        offset_vector.z = offset_vector.z - org_bone.tail.z
        matrix = Matrix.Translation(offset_vector)
        
        adjust_widget_transform_mesh(obj, matrix, local=False)

        scale = 3.0

        scale_matrix = Matrix.Diagonal((scale, scale, 1.0, 1.0))
        adjust_widget_transform_mesh(obj, scale_matrix, local=True)

    @stage.generate_bones
    def make_roll_mch_bone(self):
        org_roll = self.bones.org.roll
        # Create the MCH bone for the IK roll
        if not self.params.roll_pivot_bone or not self.get_bone(self.params.roll_pivot_bone):
            self.raise_error(f"Roll pivot bone '{self.params.roll_pivot_bone}' not found. Please specify a valid roll pivot bone.")
        name = self.copy_bone(org_roll, make_derived_name(org_roll, 'mch'))
        self.bones.mch.roll = name
        put_bone(self.obj, self.bones.mch.roll, self.get_bone(self.params.roll_pivot_bone).head)
        self.make_roll_ctrl_bone()

    def make_roll_ctrl_bone(self):
        org_roll = self.bones.org.roll
        self.bones.ctrl.roll = self.copy_bone(org_roll, make_derived_name(org_roll, 'ctrl'))

    @stage.rig_bones
    def rig_roll_mch_bone(self):
        # Constraint the roll MCH bone to the roll control bone
        if self.bones.mch.roll and self.bones.ctrl.roll:
            self.make_constraint(self.bones.mch.roll, 'COPY_ROTATION', self.bones.ctrl.roll, space="LOCAL")
            self.make_constraint(self.bones.ctrl.roll, 'LIMIT_ROTATION', use_limit_x=True, max_x=math.radians(50), space="LOCAL")


    @stage.configure_bones
    def create_widgets(self):
        create_registered_widget(self.obj, self.bones.ctrl.extra_ik, 'cube', radius=0.3, head_tail=0.5)
        create_ball_socket_widget(self.obj, self.bones.ctrl.roll)
        rollbone = self.get_bone(self.bones.ctrl.roll)
        rollbone.rotation_mode = 'XYZ'
        rollbone.lock_rotation = (False, True, True)
        rollbone.lock_location = (True, True, True)
        rollbone.lock_scale = (True, True, True)

    @classmethod
    def add_parameters(cls, params):
        super().add_parameters(params)
        params.roll_pivot_bone = bpy.props.StringProperty(
            name="Roll Pivot Bone",
            description="Add a roll pivot bone for more control over the foot roll",
        )
    @classmethod
    def parameters_ui(cls, layout, params):
        super().parameters_ui(layout, params)
        layout.prop(params, "roll_pivot_bone")