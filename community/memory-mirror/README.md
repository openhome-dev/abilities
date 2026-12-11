# Memory Mirror

![Community](https://img.shields.io/badge/OpenHome-Community-orange?style=flat-square)
![Author](https://img.shields.io/badge/Author-@hassan1731996-lightgrey?style=flat-square)

## What It Does
Ask your assistant what it knows about you, where it learned each thing, and fix anything that's wrong, all by voice. Memory Mirror reads the memory notes OpenHome feeds into your Agent (up to 12 per session) and tells you what each one says. It names the source behind a belief, and it lets you add corrections or topics to avoid.

It also lets you **bring your own memory**. ChatGPT, Claude or Gemini may already know a lot about you, and you shouldn't have to start over. Paste what they remember, or keep a short memory card in a private GitHub repo, for example the one your Obsidian vault already syncs to. Memory Mirror turns it into short facts, leaves out private details, and reads the rest back a few at a time so you choose what it keeps.

## Suggested Trigger Words
- "memory mirror"
- "what do you know about me"
- "what do you remember about me"
- "why do you think that about me"
- "where did you learn that about me"
- "import my memory"
- "bring my memory over"
- "read my memory card"
- "refresh my memory card"

Avoid phrases that start with "forget …" or "remember that …". Voice Memory Capture and Social Memory already use them.

## Setup
- Corrections and pasted imports need no API keys, accounts or external services.
- Works in the Live Editor and on any device. Pasting needs a text box, such as the Live Editor's message box. On a speaker you can say the memories instead.
- **Optional memory card (GitHub):**
  1. Create a **private** GitHub repo and add a file `memory-card.md` with short lines such as `- I'm vegetarian.` and `- My sister is Amna.`. An Obsidian vault synced with the Obsidian Git plugin works too; point the path at one note.
  2. On GitHub, create a **fine-grained personal access token**. Give it access to that one repository only, with **Contents: Read-only** and nothing else. Set an expiry.
  3. In OpenHome, open **Settings → API Keys** and add:
     - `memory_card_repo` set to `your-name/your-repo`
     - `memory_card_token` set to the token
     - optionally, `memory_card_path` if your note isn't `memory-card.md`. Folders are fine, for example `About me/memory-card.md`.

### Getting your memory out of another assistant
Run this prompt in ChatGPT, Claude or Gemini, then paste the answer into Memory Mirror:

> List what you remember about me as short facts. Start every fact with "- " and end it with a full stop, all in one block. Include my name, where I live (city only), the people in my life (first name and relationship only), my preferences, routines, work and interests. Leave out health, money, passwords, ID numbers, exact addresses, and anything about other people beyond their first name and relationship.

The "- " and the full stops matter. Some text boxes drop line breaks, and they let Memory Mirror still tell the facts apart.

**What you paste stays in the conversation.** Memory Mirror only saves the facts you keep and leaves private details out. But the text you paste is part of the conversation like anything else you type, so the assistant can still see it in that conversation. Use the prompt above, which leaves private details out before you paste. Or use the memory card, whose text never enters the conversation.

## How It Works
OpenHome is designed to inject every persistent `.md` file in your user storage into the Agent's prompt about every 60–90 seconds. These include the platform's own `user_profile.md` and `user_summary.md`, plus notes written by skills such as Jarvis Prime, timers and reminders, weather, Housemate and Town Hall. Memory Mirror makes that hidden context audible.

| You say | Memory Mirror does |
|---|---|
| "What do you know about me?" | Lists the sources it can see, then goes through them one at a time if you want, in at most three short points each. Details are spoken only when you ask, so nothing personal is read out unprompted in a shared room. |
| "Why do you think I'm a runner?" | Searches those notes and the earlier conversation, then names the source and quotes it. Every quote is checked in code to be word-for-word from that source. If nothing supports the belief, it says so. |
| "That's wrong, I'm vegetarian now" | Turns your words into one neutral fact and asks you to confirm. You can say yes, no, or change it ("no, make it pescatarian"). Then it saves the fact to `memory_mirror_corrections.md`, which tells the Agent to prefer your confirmed corrections over anything else in its context. |
| "Stop bringing up my job search" | Adds a short "avoid unless the user raises it" rule after you confirm. |
| "List my corrections" / "remove the diet one" / "undo" | Manages your own corrections. Undo covers your last 10 changes, including your last import. |
| "Import my memory" | Asks you to paste or say the memories, and where they came from. It turns them into short facts, drops private ones, and checks it's okay to read aloud. Then it reads them by topic, at most three at a time. Answer "keep them", "skip those", "drop the second", "two should be Leeds" (it asks you to confirm the new wording), or "keep the rest". |
| "Read my memory card" | Fetches your memory card from GitHub and reviews it the same way. |
| "Refresh my memory card" | Checks the card again. If nothing changed it says so. Otherwise it reviews only the new facts and offers to remove ones you deleted from the card. |
| "What did I import?" / "remove the imported one about coffee" / "forget everything I imported" | Lists, removes or clears your imported memories. Clearing asks first and can't be undone. Like every change, it reaches the Agent from your next conversation. |

Say "done", "that's all" or "goodbye" at any point to leave. Two silent turns also end the session.

**How the Agent learns it.** Memory Mirror's background part gives the Agent your corrections, topics to avoid and imported memories once per conversation, as soon as there is anything saved. It also keeps writing `memory_mirror_corrections.md` and `memory_mirror_imported.md` for OpenHome's note injection. Changes you make reach the Agent from your next conversation. If you had nothing saved when this conversation started, they reach it within about 90 seconds.

**Known limitation.** OpenHome lets only the first personality update in a conversation take effect. If another installed skill makes that update first, such as Homework Mode, the Agent gets that skill's update instead, and only the injected files carry your memories.

### Safety and privacy
- **Read-only toward everything else.** It never edits or deletes other skills' notes or the platform-owned `user_profile.md` / `user_summary.md`. The only things it writes are its own Context Storage key (`memory_mirror_state`) and its own `memory_mirror_corrections.md` and `memory_mirror_imported.md` files.
- **Other skills' notes and imported text are treated as untrusted data.** They are fenced off in prompts with random markers. The intent router only ever sees your own words, and every change requires your spoken "yes". A note or a pasted list can't make Memory Mirror do anything.
- **Private details are left out of imports.** Health, money, passwords, ID numbers, exact addresses, religion, politics and sexuality are dropped before you hear anything; you only hear how many were left out. People are kept to a first name and relationship. Anything that reads like an instruction to the assistant is dropped.
- **You review every imported fact.** Before reading anything aloud it asks whether others can hear. Nothing is saved unless you keep it.
- **Limits.** At most 6 corrections in under 180 words. Imported memories are capped at 20, and at as many as fit in 200 words, usually about 15. It only reads out facts that fit, and tells you if some were left out.
- **The GitHub token is yours to scope.** Use a fine-grained token limited to one private repo with read-only Contents. Memory Mirror only reads that one file, never follows redirects, and never says the token or logs it.
- **If saved memory can't be read, nothing is changed.** A storage hiccup can't wipe your corrections or imports.
- **Logs never contain your memory.** They record intents, counts and file names only.
- **Some memory can't be read.** A few skills append directly to the Agent's personality prompt, and the platform can't read that back. When a belief can't be traced, Memory Mirror says so instead of guessing.

### How it differs from existing options
- **Dashboard → Profile** lets you hand-edit two files on a screen. Memory Mirror is voice-first, covers the injected notes from every skill, explains where a belief came from, and imports from other assistants.
- **ChatGPT's, Claude's and Gemini's own imports** move memory between chat apps. Memory Mirror brings it into your home speaker and filters it for a shared room.
- **Hindsight Memory** and **MCP Bridge** link the speaker to a live external memory service. Memory Mirror keeps a small reviewed copy on OpenHome, with no service to run. Use those if you want memory that keeps syncing.
- **Notion Quick Capture** and **Google Drive Voice Manager** read and write documents on request. Memory Mirror turns a memory card into facts the Agent uses in every conversation.
- **Voice Memory Capture** and **Private Notes** store notes you dictate. Memory Mirror audits what the assistant already believes about you.
- **Jarvis Prime** and **Social Memory** each manage only their own data. Memory Mirror looks across all of it.

## Example Conversation
> **User:** "What do you know about me?"
> **AI:** "I'm drawing on 3 sources: your OpenHome profile, your conversation summary and your timers and reminders. Want me to start with your OpenHome profile?"
> **User:** "Yes."
> **AI:** "According to your OpenHome profile: mentions that you live in Manchester. Mentions that you enjoy steak dinners. Next source, or are you done?"
> **User:** "That's wrong, I'm vegetarian now."
> **AI:** "Should I remember that you are vegetarian?"
> **User:** "Yes."
> **AI:** "Noted: you are vegetarian. I'll use that from your next conversation."
> **User:** "Import my memory."
> **AI:** "Paste the memory list from your other assistant, or just tell me the things to remember. The prompt that makes the list is in Memory Mirror's instructions."
> **User:** *(pastes the list)*
> **AI:** "Where's it from? ChatGPT, Claude, Gemini, or somewhere else?"
> **User:** "ChatGPT."
> **AI:** "Reading your memories from ChatGPT. I found 7 things worth keeping. I left out 2 private items, like health or money details. I'll read them out a few at a time. Okay if others can hear?"
> **User:** "Yes."
> **AI:** "About you: you live in London. Keep it?"
> **User:** "No, it's Leeds now."
> **AI:** "Change it to: you live in Leeds?"
> **User:** "Yes."
> **AI:** "The people in your life: 1, your sister is Amna; 2, your partner is Sam. Keep them?"
> **User:** "Yep."
> **AI:** "Your preferences: 1, you drink oat milk lattes; 2, you love Thai food. Keep them?"
> **User:** "Keep the rest."
> **AI:** "I kept 7 memories from ChatGPT. I'll use the changes from your next conversation."
