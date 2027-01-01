"""Generate an in-memory image for the current chat turn, optionally saving to Room assets."""

from pathlib import Path

from mochi import room_store
from mochi.image_service import generate_image
from mochi.skills.base import Skill, SkillContext, SkillResult

_IMAGE_EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def _normalize_room_asset_name(raw_name: str, media_type: str) -> str:
    norm = "/".join(room_store._relative(raw_name.strip()))
    suffix = Path(norm).suffix.lower()
    if suffix not in _IMAGE_EXT_TO_MIME:
        raise room_store.RoomError(
            "invalid_file_type",
            "save_as_room_asset must use a .png, .jpg, .jpeg, or .webp filename.",
        )
    expected_ext = _MIME_TO_EXT.get(media_type)
    if expected_ext and _IMAGE_EXT_TO_MIME[suffix] != media_type:
        return str(Path(norm).with_suffix(expected_ext)).replace("\\", "/")
    return norm


class ImageGenerationSkill(Skill):
    async def execute(self, context: SkillContext) -> SkillResult:
        if context.tool_name != "generate_and_send_image":
            return SkillResult(output="Unknown image tool", success=False)
        if (
            context.actor != "main" or context.source != "chat"
            or context.transport not in {"wechat", "telegram", "web"} or not context.owner_authorized
        ):
            return SkillResult(
                output="当前无法发送图片；未调用生图服务。",
                success=False, error_code="image_unavailable", retryable=False,
            )
        save_name = str(context.args.get("save_as_room_asset") or "").strip()
        if save_name:
            try:
                room_store.require_room_edit()
                _normalize_room_asset_name(save_name, "")
            except room_store.RoomError as exc:
                return SkillResult(
                    output=f"无法保存到小屋素材（未调用生图服务）：{exc}",
                    success=False, error_code=exc.code, retryable=False,
                )

        image = await generate_image(context.args["prompt"])
        if save_name:
            try:
                final_name = _normalize_room_asset_name(save_name, image.media_type)
                saved = room_store.save_asset(final_name, image.data)
                return SkillResult(
                    output=(
                        f"已生成图片并保存到小屋素材：{saved['path']} "
                        f"（在小屋中通过 ${{MOCHI_ROOM.assetsBase}}/{saved['path']} 引用）"
                    ),
                    image=image,
                    state_changed=True,
                )
            except room_store.RoomError as exc:
                return SkillResult(
                    output=f"图片已生成但保存到小屋素材失败：{exc}",
                    image=image,
                    success=True,
                )
        return SkillResult(image=image)
