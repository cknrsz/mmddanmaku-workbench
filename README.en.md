# MMD Danmaku Migration Workbench

[简体中文](README.md) | **English**

A local Windows desktop application for migrating, AI-filtering, organizing, and batch-posting Bilibili danmaku (bullet comments). Originally built to filter out redundant viewer-made translation comments when re-uploading subtitled Touhou MMD videos, it now also supports custom LLM filtering presets, local batch editing, dual-account posting, and preloading comments for scheduled video releases.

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

I built this workbench to automate the process of retrieving, filtering, organizing, and reposting danmaku. By default, the application provides an LLM with the original comments and the video's subtitle content to distinguish translation-related comments from genuine viewer reactions and discussions. Beyond translation filtering, users can also define custom LLM presets to filter comments by their own rules (such as removing spoilers or spam).

The selected comments are then reposted to the target video through Bilibili's API endpoints, retaining their playback timestamps and visual properties. The entire workflow runs in a local desktop application with an optional manual review and local editing stage before posting.

The goal is not simply to copy text, but to **preserve the original community's viewing experience while giving creators flexible, AI-assisted control over what gets carried over**.

## Workflow

```mermaid
flowchart TD
    A["Original Bilibili video / Local files / Manual entry"] --> B["① Comment Sources (Fetch, Import & Merge)"]
    B --> Q{"Run LLM Analysis?"}

    Q -->|Yes| C["② LLM Smart Analysis"]
    S["Subtitle files (when required by preset)"] --> C

    C --> D["Exclude"]
    C --> E["Keep"]
    C --> F["Needs Manual Review"]

    D -->|Unchecked by default| G["③ Manual Review & Local Organization<br/>(Advanced Filters / Batch Replace / Dedupe / Time Offset)"]
    E -->|Checked by default| G
    F -->|Unchecked, highlighted with reasoning| G

    Q -->|Skip (select all by default)| G

    G -->|Export / Save Snapshot| X["CSV / TSV / JSON or New Snapshot"]
    G -->|Confirm Preview| H["④ Automated Delivery Queue"]
    H --> I["Target Bilibili Video"]

    style D fill:#fee2e2,stroke:#dc2626,color:#991b1b
    style E fill:#dcfce7,stroke:#16a34a,color:#166534
    style F fill:#fef3c7,stroke:#d97706,color:#92400e
    style I fill:#dcfce7,stroke:#16a34a,color:#166534
```

## Screenshots

### LLM-based analysis

![LLM-based analysis](docs/images/LLM分析页面.png)

### Automated posting

![Automated posting](docs/images/弹幕发送页面.png)

*The current screenshots show the Chinese-language interface.*

## Technical Overview

The project is a local, full-stack desktop application rather than a standalone script. It combines a web-based UI inside a native desktop window, persistent local project storage, multi-provider LLM integrations, and a background delivery scheduler that communicates with Bilibili.

| Layer | Technologies |
| --- | --- |
| Frontend | React, TypeScript, Vite, Tailwind CSS |
| Backend | Python, FastAPI |
| Data persistence | SQLite, SQLAlchemy |
| LLM integration | DeepSeek, ChatGPT (OAuth), Google AI Studio |
| Distribution | Standalone Windows 11 x64 desktop application |

Key engineering aspects include:

- **Context-aware classification & extensible presets:** Subtitle content provides the context needed to separate translations or spoilers from ordinary viewer reactions. Custom user rules are automatically wrapped in a system shell that guards against prompt injection, prevents comment text alteration, and enforces structured outputs.
- **Human-in-the-loop design:** Automated classification assists the user rather than making irreversible decisions. Uncertain items are highlighted alongside synchronized subtitles and model reasoning, and comments can be filtered, edited, deduplicated, or re-timed before submission.
- **Background task processing:** Delivery runs in a managed local queue supporting pausing, queue reordering, cancellation, and automatic retries after transient network drops.
- **Delivery state tracking:** Confirmed submissions are skipped if a canceled task is resumed. Requests sent without a confirmed receipt (e.g., due to sudden disconnects) are isolated as "pending verification" to prevent accidental duplicate posts.
- **Scheduled execution:** Posting can be prepared in advance for scheduled video releases, with dynamic release-time rechecks and automatic task prioritization.
- **Local credential protection:** Authentication credentials and API keys stay on the local machine, stored in the Windows Credential Manager or protected via Windows DPAPI depending on the provider.

## Key Features

### Multi-source comment preparation
- **Bilibili fetching:** Pull comments from one or more source videos via BV number or CID (including unavailable videos whose danmaku endpoints remain accessible), preserving playback timestamps, colors, font sizes, display modes, and supported advanced danmaku.
- **Local import & manual entry:** Import local **CSV, TSV, or JSON** files, or compose comments directly in a built-in editor.
- **Snapshot management:** Each source is stored as an independent snapshot that can be previewed, merged into a combined dataset, or exported back to CSV/TSV/JSON.

### LLM-based analysis & custom presets
- **Built-in & custom rules:** Ships with a built-in translation-filtering preset and supports user-defined **Custom LLM Filtering Presets** (e.g., removing spoilers, clearing spam, or keeping only plot discussions). An LLM-assisted preset workflow lets users turn plain-language requirements into structured filtering rules.
- **Three-way triage:** Comments are sorted into *Keep* (selected by default), *Exclude* (deselected), and *Uncertain / Manual Review* (deselected, highlighted, and paired with the model's reasoning). LLM analysis is optional and can be skipped entirely.

### Manual review & local organization
- Review any comment alongside synchronized subtitles and LLM reasoning.
- Organize datasets locally with advanced filtering, batch find-and-replace, deduplication, timestamp offset adjustments, and snapshot exporting before entering the final posting preview.

### Automated posting, dual-account & scheduled preloading
- **Reliable delivery queue:** Posts comments sequentially with configurable intervals (minimum 5 seconds) and rate-limit backoff. Supports pausing, cancellation, individual comment revocation, and automatic recovery without duplicating confirmed posts.
- **Dual-account posting:** Optionally sign in with a secondary Bilibili account to dynamically balance posting load based on account levels, with independent interval/rate-limit tracking and live switching between single- and dual-account modes.
- **Preloading for scheduled releases:** Prepare and approve comments ahead of time for videos awaiting scheduled publication. The scheduler rechecks release status 10 seconds before the expected time, adapts to schedule changes or early releases, temporarily prioritizes scheduled tasks over regular queues, and begins posting automatically once the video goes live.

## Quick Start

1. On Windows 11 x64, download `danmaku-workbench-windows-x64.zip` from [GitHub Releases](https://github.com/cknrsz/mmddanmaku-workbench/releases) and extract it to a writable directory.
2. Run `弹幕迁移工作台.exe` to launch the desktop window. No external runtime dependencies need to be installed.
3. Click the login button in the upper-right corner to sign in via Bilibili QR code. To enable AI filtering, configure an LLM provider under **Settings → LLM Model Configuration** (supports DeepSeek V4.1 Flash, ChatGPT via OAuth, and Google AI Studio via API key).

## Data Persistence and Privacy

Projects, comment snapshots, custom presets, analysis results, review decisions, and delivery logs are persisted locally across restarts.

- Bilibili session credentials (cookies, not passwords) and LLM API keys are stored in the OS credential store; ChatGPT OAuth tokens are encrypted locally with Windows DPAPI.
- Stored credentials are never sent to unrelated third parties. Normal operation communicates only with Bilibili and the configured LLM provider (which receives comments and relevant subtitles during analysis).
- Closing the application window pauses active posting and exits cleanly (with a confirmation prompt if a delivery task is currently running).

## Limitations and Responsible Use

- This project relies on unofficial Bilibili API endpoints; availability and stability are not guaranteed.
- LLM analysis consumes API credits or ChatGPT usage allowances and may incur costs.
- Migration posts new comments on the destination video and does not transfer original authorship or submission timestamps.
- Users are responsible for reviewing content before posting and complying with platform rules.
- Codex was used as a development assistant for this project.

## Feedback

Report bugs through [GitHub Issues](https://github.com/cknrsz/mmddanmaku-workbench/issues). Application logs are stored at `data\logs\workbench.jsonl` (please inspect logs for sensitive information before sharing).

## Third-Party Components and Artwork

The ChatGPT sign-in button uses the official logo from the OpenAI DevKit ([source](https://github.com/openai/sign-in-with-chatgpt-devkit/blob/0a36fefeb913055c8c7a1a29b63d82b96b2e841a/assets/brand/chatgpt-button-white-21.svg)).

The interactive pull cord for switching between light and dark themes is based on [Galactrex UI – Pull Cord](https://galactrex.com/ui/pull-cord/), subject to the [Galactrex UI License](https://galactrex.com/ui/license/).

The optional pull-cord character artwork uses Yukkuri-style illustrations by **らの** from the 「らの式立ち絵」 series (Cirno in light mode, Daiyousei in dark mode). For copyright reasons, original artwork and generated PNGs are not bundled and can be downloaded from the creator:

- Cirno (ゆっくりチルノ): [Distribution page](https://booth.pm/en/items/6141823) · [PSD download](https://booth.pm/downloadables/5221454?variation_id=10373165)
- Daiyousei (ゆっくり大妖精): [Distribution page](https://booth.pm/en/items/6141847) · [PSD download](https://booth.pm/downloadables/5221490?variation_id=10373209)

Place `ゆっくりチルノ.psd` and `ゆっくり大妖精.psd` in `data\yukkuri\PSD` and run `tools\yukkuri\转换油库里素材.exe` (works offline), then refresh the page.

Artwork creator: らの · [YouTube channel](https://www.youtube.com/@rano-chan). Please follow the creator's terms of use and the Touhou Project fan content guidelines. The project license does not apply to third-party assets.