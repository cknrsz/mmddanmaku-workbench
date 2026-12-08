# MMD Danmaku Migration Workbench

[简体中文](README.md) | **English**

A full-stack application that uses large language models (LLMs) to preserve historical viewer comments when bringing older videos back to a new audience on Bilibili.

## Background and Motivation

### What is danmaku?

Bilibili is a Chinese video-sharing platform with a distinctive commenting system called **danmaku** (also known as bullet comments). Unlike ordinary comments displayed below a video, each danmaku comment is linked to a specific playback timestamp. When another viewer reaches that point in the video, the comment appears directly on the video, often scrolling across the screen.

This creates a shared viewing experience even when viewers are watching the same video years apart. Viewers use danmaku to share reactions, make jokes, discuss specific scenes, and sometimes translate foreign-language dialogue for one another.

### Why migrate and filter these comments?

Imagine that a foreign-language video was uploaded to Bilibili ten years ago without Chinese subtitles. Some viewers translated the dialogue through danmaku, while others shared their reactions, jokes, and discussions. Over time, these comments became part of the viewing experience.

Ten years later, a new version of the same video with proper Chinese subtitles is uploaded. The original viewer reactions are worth preserving, but the old translation comments are now redundant. Simply copying every comment would clutter the screen with a second layer of translations.

For example, consider the following comments from the original video (shown here in English for illustration):

| Playback time | Original comment | Desired action |
| --- | --- | --- |
| 00:42 | “I won't give up.” (translation of the dialogue) | Exclude |
| 00:42 | “That expression is priceless!” | Keep |
| 00:43 | “The previous line was translated incorrectly.” | Exclude |
| 00:45 | “I remember watching this years ago.” | Keep |

Manually reviewing hundreds or thousands of comments, identifying translations, and reposting the remaining comments at their original timestamps is a time-consuming task. Simple keyword matching is not sufficient because the same sentence could be a translation or an independent viewer reaction, depending on the context.

### How this project solves the problem

I built this workbench to automate the process of retrieving, filtering, and reposting danmaku. The application provides an LLM with the original comments and the video's subtitle content. By comparing the comments with the dialogue and its translation, the model identifies translation-related comments while preserving unrelated viewer reactions and discussions.

The selected comments are then reposted to the new video through Bilibili's API endpoints, retaining their playback timestamps and visual properties. The entire workflow is managed through a web-based frontend and a local backend, with an optional manual review step to correct the model's decisions before posting.

The goal is not simply to copy text, but to **preserve the original community's viewing experience while removing content made redundant by the new subtitles**.

## Workflow

```mermaid
flowchart TD
    A[Original Bilibili video] --> B[Retrieve timestamped comments]
    B --> C[LLM-based classification]
    S[Subtitle files] --> C
    C --> D[Translation-related: exclude by default]
    C --> E[Other comments: keep by default]
    C --> F[Uncertain: flag for review]
    D --> G[Review and confirm]
    E --> G
    F --> G
    B -. Skip LLM analysis .-> G
    G --> H[Automated posting queue]
    H --> I[New subtitled video]
```

The tool was originally developed for Chinese-subtitled Touhou Project MMD (MikuMikuDance) videos, but the workflow can also be used for other Bilibili videos with similar needs.

## Screenshots

### 1. Comment retrieval

![Comment retrieval](docs/images/弹幕拉取页面.png)

### 2. LLM-based classification

![LLM-based classification](docs/images/LLM分析页面.png)

### 3. Manual review

![Manual review](docs/images/弹幕审核页面.png)

### 4. Automated posting

![Automated posting](docs/images/弹幕发送页面.png)

The current screenshots show the Chinese-language interface.

## Technical Overview

The project is a local, full-stack application rather than a standalone script. It combines a web interface, persistent project data, LLM integrations, and a background task system that communicates with Bilibili.

| Layer | Technologies |
| --- | --- |
| Frontend | React, TypeScript, Vite, Tailwind CSS |
| Backend | Python, FastAPI |
| Data persistence | SQLite, SQLAlchemy |
| LLM integration | DeepSeek, ChatGPT (OAuth), Google AI Studio |
| Distribution | Portable Windows application |

Key engineering aspects include:

- **Context-aware classification:** subtitle content provides the context needed to distinguish translations from ordinary viewer comments. Uncertain results are exposed to the user along with the model's reasoning for the classification.
- **Human-in-the-loop design:** automated classification assists the user rather than making irreversible decisions. Comments can be edited, selected, excluded, or re-timed before submission.
- **Background task processing:** posting continues independently of the browser interface while the local backend is running. Tasks support queueing, pausing, cancellation, and retries.
- **Delivery state tracking:** confirmed submissions are not reposted when a task is resumed. Requests with unknown outcomes are tracked separately for verification, rather than automatically being treated as failures.
- **Scheduled execution:** posting can be prepared before a video becomes public, with release-time changes and task priorities handled by the scheduler.
- **Local credential protection:** authentication credentials are stored in the operating system's credential store or protected using Windows DPAPI, depending on the provider.

## Getting Started

1. On Windows 11 x64, download `danmaku-workbench-windows-portable-x64.zip` from [GitHub Releases](https://github.com/cknrsz/mmddanmaku-workbench/releases).
2. Extract the entire archive to a writable directory and run `弹幕迁移工作台.exe`. Keep the executable and the `_internal` directory together. No separate installation of Python, Node.js, or other runtime dependencies is required for normal use.
3. The workbench opens in your default browser. Use the login button in the upper-right corner and scan the QR code with the Bilibili mobile app.
4. Configure an LLM provider under Settings → Danmaku LLM Analysis if you want to use automatic classification.

The supported providers include DeepSeek V4.1 Flash, ChatGPT through OAuth, and Google AI Studio through an API key. For Google AI Studio, enter your [API key](https://aistudio.google.com/apikey), retrieve the available models, and select a Gemini or Gemma 4 model. The saved key is used to load the model list when the provider settings are opened again. Thinking options depend on the selected model; the analysis console can display Gemini thinking summaries or thinking text returned by Gemma 4.

## Core Features

### Comment retrieval and preservation

Create a project using the destination video's BV number (Bilibili's public video identifier) and select the video part you want to populate with comments. Then retrieve comments from one or more source videos using their BV numbers or CIDs (identifiers for individual video parts).

Multiple comment collections can be merged into a single dataset. Even comments from an unavailable video may still be retrievable if its CID is known and the platform continues to expose the data.

The application preserves the original comments' playback timestamps, colors, font sizes, and display modes, including supported advanced danmaku formats.

### Subtitle-aware LLM classification

Upload foreign-language subtitles, Chinese subtitles, or both. The application accepts ASS and SRT files, including TXT files containing either subtitle format.

The model assigns comments to three categories:

| Category | Default behavior |
| --- | --- |
| Translations and translation-related discussions | Excluded |
| Other viewer comments | Included |
| Uncertain cases | Excluded and highlighted for review, with the model's explanation |

LLM analysis is optional. If skipped, all retrieved comments are initially selected for manual review. The same dataset can also be analyzed again using a different model without deleting previous analysis results.

### Manual review and timestamp adjustment

Users retain full control over which comments are reposted. The review interface supports editing comment text, changing playback offsets, and applying timestamp changes to subsequent comments in bulk. This is useful when the destination video has timing differences compared with the source.

A final preview is available before posting begins.

### Automated posting and recovery

Once the user confirms the selection, the backend submits comments one by one through Bilibili's unofficial API endpoints. Posting intervals and waiting periods after rate-limit responses are configurable.

- Pausing a task holds the current task and the tasks behind it. Canceling it marks unsent comments as canceled and allows the next queued task to proceed.
- Confirmed successful submissions are skipped if a canceled task is resumed. Individual pending comments can also be canceled and retried later.
- A comment is marked as failed after four rate-limit responses and can be retried later.
- If a request is sent but no confirmation is received, the comment is marked as requiring verification. The user should check Bilibili before retrying to avoid duplicate comments.
- Interrupted network connections are retried after connectivity is restored. Shutting down the backend pauses posting tasks.

Canceling a submission in the workbench does not delete comments that have already been posted to Bilibili.

## Additional Features

### Dual-account posting

A secondary Bilibili account can be added in Settings. When dual-account mode is enabled, posting tasks are dynamically distributed between the two accounts. Users can switch between single-account and dual-account operation while a task is running. Both accounts use the same configured posting and retry rules, with independent timing and rate-limit wait states.

### Preloading comments for scheduled video releases

For videos that have already passed moderation and transcoding but are waiting for scheduled publication, the entire comment preparation workflow can be completed in advance. The workbench can detect eligible uploads belonging to the primary account and automatically start posting after the destination video becomes public.

The scheduler accounts for changes in the expected publication time, early publication, delayed publication, and multiple pending tasks. It can temporarily pause an ordinary posting task to prioritize a scheduled release, then resume the previous task automatically.

The backend rechecks publication status 10 seconds before the expected release time. If the time is unchanged, posting begins 5 seconds after the scheduled release. Users can also manually refresh the expected publication time. If the video is already public, the workbench can ask whether to begin posting immediately.

Scheduled tasks are prioritized by expected posting time, with project creation time used to break ties. To start on schedule, the backend must be running and the computer must be online at least 10 seconds before the expected release and throughout posting. If a scheduled release occurs while the backend is offline, the application asks whether to resume the overdue task on the next launch.

## Data Persistence and Privacy

Projects, retrieved comments, analysis results, review decisions, and posting records are stored locally and persist across application restarts.

- Bilibili login credentials (such as cookies, not account passwords) and LLM API keys are stored in the system credential store. Bilibili sessions can be reused and renewed when necessary.
- ChatGPT authentication tokens are protected locally using Windows Data Protection API (DPAPI). Signing out clears local tokens and attempts to revoke the remote authorization.
- The application does not send stored credentials to unrelated third parties. Normal use still requires communication with Bilibili and the selected LLM provider. During LLM analysis, comments and relevant subtitle content are sent to that provider for processing.

Closing the browser does not stop the backend. As long as the backend remains active, posting tasks can continue. The interface can be reopened at `http://127.0.0.1:8000/`.

## Limitations and Responsible Use

- This is an independent project and uses unofficial Bilibili API endpoints. Their availability and stability are not guaranteed.
- Migration creates new comments on the destination video; it does not transfer the original authorship or original submission dates.
- LLM classification is not always accurate. Review the selected comments when necessary before posting.
- LLM requests may consume API credits or account usage allowances and may incur costs.
- Users are responsible for following platform rules and respecting the rights of original content creators and commenters.
- Codex was used as a development assistant for this project.

## Feedback

Report bugs through [GitHub Issues](https://github.com/cknrsz/mmddanmaku-workbench/issues). Application logs are located at `data\logs\workbench.jsonl`. Check logs for sensitive information before sharing them.

## Third-Party Components and Artwork

The ChatGPT sign-in button uses the official logo from the OpenAI DevKit ([source](https://github.com/openai/sign-in-with-chatgpt-devkit/blob/0a36fefeb913055c8c7a1a29b63d82b96b2e841a/assets/brand/chatgpt-button-white-21.svg)).

The interactive pull cord for switching between light and dark themes is based on [Galactrex UI – Pull Cord](https://galactrex.com/ui/pull-cord/), subject to the [Galactrex UI License](https://galactrex.com/ui/license/).

The optional pull-cord character artwork uses Yukkuri-style illustrations by **らの** from the 「らの式立ち絵」 series. Cirno is used in light mode and Daiyousei in dark mode.

For copyright reasons, the original artwork and generated PNG files are not included. They can be obtained from the creator:

- Cirno (ゆっくりチルノ): [Distribution page](https://booth.pm/en/items/6141823) · [PSD download](https://booth.pm/downloadables/5221454?variation_id=10373165)
- Daiyousei (ゆっくり大妖精): [Distribution page](https://booth.pm/en/items/6141847) · [PSD download](https://booth.pm/downloadables/5221490?variation_id=10373209)

Place `ゆっくりチルノ.psd` and `ゆっくり大妖精.psd` in `data\yukkuri\PSD` and run `tools\yukkuri\转换油库里素材.exe`. The converter includes its dependencies and works offline. Refresh the browser after conversion.

Artwork creator: らの · [YouTube channel](https://www.youtube.com/@rano-chan).

Follow the creator's terms of use and the Touhou Project fan content guidelines. The project license does not apply to third-party assets.
