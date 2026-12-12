# Cookie 目录

把浏览器导出的 **Netscape HTTP Cookie File** 放在这里，程序会自动扫描并按平台匹配：

- YouTube 需要 `SID` / `__Secure-3PSID` / `LOGIN_INFO` 之一，域名 `.youtube.com`。
- Niconico 需要 `user_session`，域名 `.nicovideo.jp`。
- 同一平台有多个文件时，取修改时间最新的一个。

文件名随意，例如：

```text
youtube.txt
nicovideo.txt
```

不要在这里提交真实 cookie。`.gitignore` 已忽略除本说明外的 cookie 文件。
