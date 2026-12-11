import bpy

from rigify.utils.bones import new_bone
from rigify.generate import Generator, get_xy_spread
from rigify.utils.rig import get_rigify_target_rig
from rigify.utils.rig import get_rigify_type
from rigify.utils.naming import make_original_name, ROOT_NAME
from rigify.ui import rigify_report_exception
from rigify.utils.errors import MetarigError


class Generator_gamerig(Generator):
    
    def generate(self):
        target_rig = get_rigify_target_rig(self.metarig.data)
        if target_rig is None or (
            target_rig.animation_data is None
            and target_rig.data.animation_data is None
        ):
            super().generate()
            return

        obj_anim_backup = self.__backup_anim_data(target_rig.animation_data)
        data_anim_backup = self.__backup_anim_data(target_rig.data.animation_data)

        try:
            super().generate()
        finally:
            self.__restore_anim_data(target_rig, obj_anim_backup)
            self.__restore_anim_data(target_rig.data, data_anim_backup)

    @staticmethod
    def __backup_anim_data(anim_data):
        if anim_data is None:
            return None

        backup = {
            "action": anim_data.action,
            "action_slot": getattr(anim_data, "action_slot", None),
            "nla_tracks": [],
        }

        for track in anim_data.nla_tracks:
            strips = []
            for strip in track.strips:
                strips.append({
                    "name": strip.name,
                    "action": strip.action,
                    "action_slot": getattr(strip, "action_slot", None),
                    "frame_start": strip.frame_start,
                    "frame_end": strip.frame_end,
                    "action_frame_start": strip.action_frame_start,
                    "action_frame_end": strip.action_frame_end,
                    "blend_type": strip.blend_type,
                    "influence": strip.influence,
                    "extrapolation": strip.extrapolation,
                    "mute": strip.mute,
                })
            backup["nla_tracks"].append({
                "name": track.name,
                "mute": track.mute,
                "is_solo": track.is_solo,
                "strips": strips,
            })

        return backup

    @staticmethod
    def __restore_anim_data(id_block, backup):
        if backup is None:
            return

        if id_block.animation_data is None:
            id_block.animation_data_create()

        anim = id_block.animation_data
        anim.action = backup["action"]
        if backup["action_slot"] is not None and hasattr(anim, "action_slot"):
            anim.action_slot = backup["action_slot"]

        if backup["nla_tracks"] and len(anim.nla_tracks) == 0:
            for t_data in backup["nla_tracks"]:
                track = anim.nla_tracks.new()
                track.name = t_data["name"]
                track.mute = t_data["mute"]
                track.is_solo = t_data["is_solo"]
                for s_data in t_data["strips"]:
                    strip = track.strips.new(
                        name=s_data["name"],
                        start=int(s_data["frame_start"]),
                        action=s_data["action"],
                    )
                    if hasattr(strip, "action_slot"):
                        strip.action_slot = s_data["action_slot"]
                    strip.action_frame_start = s_data["action_frame_start"]
                    strip.action_frame_end = s_data["action_frame_end"]
                    strip.frame_end = s_data["frame_end"]
                    strip.blend_type = s_data["blend_type"]
                    strip.influence = s_data["influence"]
                    strip.extrapolation = s_data["extrapolation"]
                    strip.mute = s_data["mute"]

    # Removing this for now as it creates an error if the metarig is called 'Armature'
    # def __init__(self, context, metarig):
    #     super().__init__(context, metarig)
    #     if not metarig.data.rigify_rig_basename:
    #         metarig.data.rigify_rig_basename = "Armature"

    # Added this just to make game.raw_copy work, which is identical to raw_copy
    def _Generator__rename_org_bones(self, obj):
        # Make a list of the original bones, so we can keep track of them.
        original_bones = [bone.name for bone in obj.data.bones]

        # Add the ORG_PREFIX to the original bones.
        for i in range(0, len(original_bones)):
            bone = obj.pose.bones[original_bones[i]]

            # Preserve the root bone as is if present
            if bone.name == ROOT_NAME:
                if bone.parent:
                    raise MetarigError('Root bone must have no parent')
                if get_rigify_type(bone) not in ('', 'basic.raw_copy'):
                    raise MetarigError('Root bone must have no rig, or use basic.raw_copy')
                continue

            # This rig type is special in that it preserves the name of the bone.
            if get_rigify_type(bone) not in ('basic.raw_copy', 'game.basic.raw_copy'):

                bone.name = make_original_name(original_bones[i])
                original_bones[i] = bone.name

        self.original_bones = original_bones

    
    def _Generator__create_root_bone(self):
        obj = self.obj
        metarig = self.metarig

        #----------------------------------
        # Create the root bone.
        if ROOT_NAME in obj.data.bones:
            root_bone = ROOT_NAME
        else:
            root_bone = new_bone(obj, ROOT_NAME)
            spread = get_xy_spread(metarig.data.bones) or metarig.data.bones[0].length
            spread = float('%.3g' % spread)
            scale = spread/0.589
            obj.data.edit_bones[root_bone].head = (0, 0, 0)
            obj.data.edit_bones[root_bone].tail = (0, scale, 0)
            obj.data.edit_bones[root_bone].roll = 0
        self.root_bone = root_bone
        self.bone_owners[root_bone] = None

        # Only this line changed. The rest is a straight copy from Generator
        bpy.ops.object.mode_set(mode='POSE')
        obj.pose.bones[root_bone].rotation_mode = 'XYZ'
        bpy.ops.object.mode_set(mode='EDIT')

    def _Generator__lock_transforms(self):
        super()._Generator__lock_transforms()

        # Unlock on DEF- bones
        for pb in self.obj.pose.bones:
            if "DEF-" in pb.name:
                pb.lock_location = (False, False, False)
                pb.lock_rotation = (False, False, False)
                pb.lock_rotation_w = False
                pb.lock_scale = (False, False, False)

        
# Part of the execute function for the class below
def generate_rig(context, metarig):
    """ Generates a rig from a metarig.

    """
    # Initial configuration
    rest_backup = metarig.data.pose_position
    metarig.data.pose_position = 'REST'

    try:
        Generator_gamerig(context, metarig).generate()

        metarig.data.pose_position = rest_backup
        metarig.hide_set(True, view_layer=context.view_layer)

    except Exception as e:
        # Cleanup if something goes wrong
        print("Rigify: failed to generate rig.")

        bpy.ops.object.mode_set(mode='OBJECT')
        metarig.data.pose_position = rest_backup

        # Continue the exception
        raise e


class GAMERIG_OT_generate(bpy.types.Operator):
    """Generates a rig from the active metarig armature"""

    bl_idname = "pose.gamerig_generate"
    bl_label = "GameRig Generate Rig"
    bl_options = {'UNDO'}
    bl_description = 'Generates a rig from the active metarig armature'

    def execute(self, context):
        try:
            generate_rig(context, context.object)
        except MetarigError as rig_exception:
            import traceback
            traceback.print_exc()

            rigify_report_exception(self, rig_exception)
        except Exception as rig_exception:
            import traceback
            traceback.print_exc()

            self.report({'ERROR'}, 'Generation has thrown an exception: ' + str(rig_exception))
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')

        return {'FINISHED'}


classes = [
    GAMERIG_OT_generate,
]

def register():
    from bpy.utils import register_class
    for c in classes:
        print("registering", c)
        register_class(c)

def unregister():
    from bpy.utils import unregister_class
    for c in classes:
        unregister_class(c)
