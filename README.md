# 评书文字改写工具

把电子书或一段文字改成评书口播稿。支持 TXT、PDF、DOCX、EPUB 和直接粘贴。用本地规则生成初稿，也可以接入兼容 OpenAI 的模型接口精修。

## 安装和试用

需要 Python 3.10 或以上。进入项目目录运行：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8002
```

在 macOS 或 Linux 上，把 `.\.venv\Scripts\python` 换成 `.venv/bin/python`。

打开 [http://127.0.0.1:8002](http://127.0.0.1:8002)，上传 [样例书稿](samples/river-lantern.txt)，保留「本地规则」，点击「开始改写」。完成后可下载：

| 文件 | 用途 |
| --- | --- |
| `pingshu_script.md` | 审读和修改完整评书稿 |
| `pingshu_marked.txt` | 带慢讲、快讲、低声或停顿标记的通用口播稿 |
| `voxcpm2_script.txt` | 带括号导演提示的 VoxCPM2 输入稿 |

本地规则离线运行。程序在 `workspace/jobs/` 保存原稿、进度和输出。任务中断时，可从任务页继续改写。

## 可选的模型精修

复制 `.env.example` 为 `.env`。在 `PINGSHU_LOCAL_LLM_*` 配置本地 Ollama，或在 `PINGSHU_CLOUD_LLM_*` 配置兼容 OpenAI 的服务地址、模型名和 API Key。页面选择「LLM 精修」，再选已配置的后端。该模式会把待改写文本发送给所选服务。

请使用有权处理的文本。程序以本机单人使用为默认方式。

## 自检

```powershell
.\.venv\Scripts\python scripts\smoke_test.py
```

自检走网页表单、任务处理和下载接口，在临时目录生成三个稿件，无需模型或 API Key。
