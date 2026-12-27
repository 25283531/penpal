# 月度人物 zip 导入格式 v1

后台「新增人物」处上传，或 `POST /api/v1/admin/characters/import-zip`
（管理员登录，请求体为 zip 原始字节，`Content-Type: application/zip`）。
格式说明接口：`GET /api/v1/admin/characters/import-format`。

一个 zip 一位人物，可套一层文件夹：

```
US07.zip
├── profile.json   必填，UTF-8 JSON
├── avatar.jpg     必填，JPEG 头像（公开）
├── life1.jpg      可选，时机合适时随回信寄出
├── life2.jpg      可选，时机合适时随回信寄出
└── work.jpg       可选，工作照，存为 life3.jpg，时机合适时随回信寄出
```

## profile.json

必填：`id`（如 `US07`，2 字母+2 数字）、`name`、`gender`、
`occupation`、`personality`、`writing_style`、`boundaries`、
`life_history`（定稿人生经历）。

可选：`name_en`、`age`（18–120）、`occupation_en`、`city`、
`city_en`、`motto`、`motto_en`、`personality_en`、
`writing_style_en`、`boundaries_en`、`life_history_en`、
`interaction_personality`、`hobbies[]`、`topics[]`。
双语 `*_en` 在刊期发布校验时必填，导入时可缺。

## 校验与落点

- zip ≤20MB、文件 ≤20 个、单张照片 ≤5MB、profile ≤256KB；
  路径穿越、嵌套目录、符号链接、非 JPEG 一律拒绝并一次列全问题。
- 导入恒为草稿（draft），用户不可见；四张照片齐
  `photo_status=ready`，缺图为 `pending` 并返回 warnings。
- 照片存数据卷 `DATA_DIR/photos/<id>/`，经
  `/static/photos/<id>/avatar.jpg` 等原 URL 服务（life 层仍走
  签名+本人 token 门控）；同 ID 已存在拒绝覆盖。
- 照片均为 AI 生成虚拟人物图，展示处须标注。
