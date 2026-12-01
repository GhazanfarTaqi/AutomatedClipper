# ClipBot Dashboard

Local web app: manage streamers, connect YouTube / Facebook / Instagram, and run or schedule clip posting.
## Environment Variables:
1. CLIPBOT_BASE_URL = BASE_APP_DOMAIN | localhost:8000
## Run
1. Install `ffmpeg` and `yt-dlp`, then `pip install -r requirements.txt`
2. `uvicorn app:app --host 127.0.0.1 --port 8000`
3. Open http://localhost:8000

If port 8000 is already used by another app, set the OAuth base URL to the
same port you run ClipBot on. For example, in PowerShell:

```powershell
$env:CLIPBOT_BASE_URL = "http://localhost:8011"
uvicorn app:app --host 127.0.0.1 --port 8011
```

In that case, register `http://localhost:8011/auth/google/callback` as the
authorized redirect URI in Google Cloud, then open http://localhost:8011.

## First-time setup (Accounts tab)
- **Twitch**: create an app at dev.twitch.tv/console, paste Client ID and secret.
- **YouTube**: Google Cloud project, enable YouTube Data API v3, create an OAuth *Web* client,
  add the redirect URI shown in the app, paste ID and secret, click Connect YouTube.
- **Facebook + Instagram**: Create a Meta Business app and a Facebook Login for Business
  configuration using a **User access token**. Enable `pages_show_list`, `pages_manage_posts`,
  `pages_read_engagement`, `pages_read_user_content`, `instagram_basic`, and
  `instagram_content_publish` in the configuration, and add the callback URI shown under Accounts.
  Ensure each permission is Ready for testing. Enter the App ID, App Secret, and configuration ID,
  connect, then select your Page. Instagram must be a linked Business/Creator account.
- Credentials are stored in `clipbot.db` on your machine. Keep it private and don't expose the app
  to the internet: it has no login.

## Using it
- **Streamers tab**: add Twitch usernames and tick "Permission confirmed" only after the streamer agrees.
  Unticked streamers are never clipped.
- **Settings tab**: game filter, min views, clip length, platforms, YouTube visibility, auto-run interval.
- **Dashboard**: "Run now" or enable auto-run; the activity log and recent posts update live.
- **Videos tab**: upload a video you own or may edit, choose **Transcribe & suggest clips**, select or
  adjust a timestamp range, render and review the vertical preview, then click **Approve & post**.
- **AI settings**: add a Groq API key and choose chat and transcription model IDs. The default models
  are `openai/gpt-oss-20b` and `whisper-large-v3-turbo`; the key is stored locally in `clipbot.db`.
  The video stays on this machine, but its audio and timestamped transcript are sent to Groq when you
  start analysis. The app does not post without the explicit approval button.

## Notes
- Auto-run only works while the app is running. For 24/7 use, host it on a small VPS behind a login or VPN.
- YouTube forces uploads to private until Google audits your API project.
- Instagram Reels posting uses resumable upload; in development mode it works for your own account.
- Uploaded source videos and rendered previews are stored in `video_uploads/` until you delete them
  from the Videos tab. Upload limit: 2 GB and four hours per video.
