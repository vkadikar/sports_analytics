# Commish Bot in the iMessage group chat

Anyone in the league's group chat can text `@commishbot` and a question, and Commish Bot replies in
the chat, quoting the question. Apple has no iMessage API, so this runs on the commissioner's Mac,
which reads new messages from Messages' database and sends replies through the Messages app.

## How it behaves

- **Trigger:** only a message that starts with `@commishbot` (any capitalisation, leading spaces
  allowed) followed by a space or nothing. `hey @commishbot` and `@commishbotty` don't count, and
  editing a message later doesn't trigger it. Run `commishbot --self-test` to check the rule.
- **What the bot sees:** the question plus the last 3 questions and answers in the chat. No other
  message ever leaves the Mac. The sender's contact name is matched to their team on the server.
- **Tools:** the League Hub's Commish Bot in iMessage mode (`"channel": "imessage"` on
  `/api/commish-bot/chat`): the same persona and league data tools as the website, but no
  `run_python`, and short plain-text replies. The website chat is unchanged.
- **Limit:** 30 questions per person per day (league time; change it with `--daily-limit N`). The
  next one gets a canned "come back tomorrow" reply; anything after that is ignored until the next day.
- **Mac asleep:** questions are answered, oldest first, when it wakes.
- **Replies come from the commissioner's number**, prefixed `🤖 Commish Bot ↩️ Name: "question"`.
  Messages can't send a true threaded reply from a script.

## Setup

1. Install (builds the program into `~/Library/Application Support/league-hub-imessage/`):

   ```sh
   soccer/league_hub/imessage/install.sh --chat "fantasy prem⚽️" --my-name "Varun Kadikar"
   ```

2. Give **only that program** Full Disk Access, which it needs to read Messages' database: System
   Settings → Privacy & Security → Full Disk Access → **+**, press **⌘⇧G**, paste
   `~/Library/Application Support/league-hub-imessage/commishbot`, and choose **Open**. Nothing
   else, python3 included, needs it. The log says when it can't read the database yet.
3. The first reply it sends asks to control Messages: click **Allow**.

The log is `~/Library/Logs/league-hub-commishbot.log`. To stop: `install.sh --uninstall`, then remove
the program from Full Disk Access.

To test without the group, listen to your own iMessage thread instead:
`--chat-identifier you@icloud.com --my-handle you@icloud.com --my-name "Your Name"`, and text yourself
`@commishbot ...`. `--api http://127.0.0.1:5000` points it at a local copy of the site.
