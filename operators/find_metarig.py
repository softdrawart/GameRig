import bpy

from rigify.utils.rig import get_rigify_target_rig

from ..utils.ui import is_gamerig_metarig


def find_gamerig_metarig(rig, scene):
    for obj in scene.objects:
        if is_gamerig_metarig(obj) and get_rigify_target_rig(obj.data) == rig:
            return obj

    return None


def find_gamerig_target_rig(metarig, scene):
    rig = get_rigify_target_rig(metarig.data)
    if (
        rig is not None
        and rig.type == 'ARMATURE'
        and 'rig_id' in rig.data
        and scene.objects.get(rig.name) == rig
    ):
        return rig

    return None


class POSE_OT_gamerig_find_metarig(bpy.types.Operator):
    """Find and edit the metarig linked to the active generated rig"""

    bl_idname = "pose.gamerig_find_metarig"
    bl_label = "Find GameRig Metarig"
    bl_description = "Switch to the metarig linked to this generated rig"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.object
        return obj is not None and obj.type == 'ARMATURE' and 'rig_id' in obj.data

    def execute(self, context):
        rig = context.object
        metarig = find_gamerig_metarig(rig, context.scene)

        if metarig is None:
            self.report({'WARNING'}, "No linked GameRig metarig found in this scene")
            return {'CANCELLED'}

        if context.view_layer.objects.get(metarig.name) != metarig:
            self.report({'WARNING'}, "The linked metarig is not in the current view layer")
            return {'CANCELLED'}

        if rig.data.pose_position != 'REST':
            rig.data.pose_position = 'REST'

        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        for obj in context.selected_objects:
            obj.select_set(False)

        metarig.hide_set(False, view_layer=context.view_layer)
        metarig.select_set(True)
        context.view_layer.objects.active = metarig
        #metarig.data.pose_position = 'REST'
        bpy.ops.object.mode_set(mode='POSE')

        return {'FINISHED'}


class POSE_OT_gamerig_find_rig(bpy.types.Operator):
    """Select the generated rig linked to the active metarig"""

    bl_idname = "pose.gamerig_find_rig"
    bl_label = "Switch to Generated GameRig"
    bl_description = "Switch to the generated rig linked to this metarig"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        metarig = context.object
        return (
            metarig is not None
            and is_gamerig_metarig(metarig)
            and find_gamerig_target_rig(metarig, context.scene) is not None
        )

    def execute(self, context):
        metarig = context.object
        rig = find_gamerig_target_rig(metarig, context.scene)

        if rig is None:
            self.report({'WARNING'}, "No generated GameRig found in this scene")
            return {'CANCELLED'}

        if context.view_layer.objects.get(rig.name) != rig:
            self.report({'WARNING'}, "The generated rig is not in the current view layer")
            return {'CANCELLED'}

        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        for obj in context.selected_objects:
            obj.select_set(False)

        rig.select_set(True)
        context.view_layer.objects.active = rig
        rig.data.pose_position = 'POSE'
        bpy.ops.object.mode_set(mode='POSE')

        return {'FINISHED'}


classes = (
    POSE_OT_gamerig_find_metarig,
    POSE_OT_gamerig_find_rig,
)


def register():
    from bpy.utils import register_class
    for cls in classes:
        register_class(cls)


def unregister():
    from bpy.utils import unregister_class
    for cls in classes:
        unregister_class(cls)
