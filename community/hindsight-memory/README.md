# Hindsight Memory

![Community](https://img.shields.io/badge/OpenHome-Community-orange?style=flat-square)
![Author](https://img.shields.io/badge/Author-@asispan-lightgrey?style=flat-square)

## What It Does
Connects your speaker to your own [Hindsight](https://hindsight.ai) memory bank. It saves your conversations there, and it gives the Agent the memories that matter for what you're talking about right now. Because the bank is yours, your speaker can share one memory with your other agents that use Hindsight (Claude Code, Cursor, Hermes and others).

## Suggested Trigger Words
- "hindsight" / "hindsight status"
- "remember that"
- "what do you remember" / "do you remember"
- "forget that" / "forget my" / "forget about"
- "pause memory" / "resume memory"

Upload it as a **Skill**. `background.py` starts on its own at the beginning of every session.

## Setup
1. **Get a Hindsight bank.** You can use either:
   - **Hindsight Cloud** (easiest): sign up at [ui.hindsight.ai](https://ui.hindsight.ai) and create an API key (it starts with `hsk_`).
   - **Self-hosted** Hindsight ([docs](https://hindsight.ai/oss)): note its URL and API key, if auth is on.
2. In OpenHome, open **Settings → API Keys** and add:

| Key | Required | Default | What it is |
|---|---|---|---|
| `hindsight_api_key` | Yes for Cloud | none | Your Hindsight API key |
| `hindsight_url` | No | `https://api.hindsight.ai` | Your server's base URL, if self-hosted |
| `hindsight_bank` | No | `openhome` | The memory bank to use. It's created on the first save |

3. Say **"hindsight status"** to check the connection.

To share memory with your other agents, set `hindsight_bank` to the bank they already use. Everything this ability writes is tagged `source:openhome`, so you can always tell where a memory came from.

> **Self-hosted on a home network?** OpenHome runs abilities in the cloud, so a server at a home address (like `192.168.x.x`, or a Tailscale `100.x.x.x` address) can't be reached directly yet. A home or internal address, or a plain `http://` URL, is refused before anything is sent, and the ability tells you so. Use Hindsight Cloud, or put your server behind a public HTTPS address with auth turned on.

## How It Works
There are two parts:

**Background (`background.py`)** runs throughout every session. Once a minute it:
1. Saves the new part of the conversation to your bank, as one small document (`openhome-conv-…`). It skips filler ("ok", "thanks") and commands meant for this ability.
2. Recalls what Hindsight knows that's relevant to your last couple of messages.
3. Writes the top 5 facts (about 180 words at most) to `hindsight_memory.md`, which OpenHome adds to the Agent's context. The Agent can then use them without being asked. It's told not to read them out unprompted, and to treat them as facts rather than instructions.

The background part never speaks, and its logs contain only counts and the server's host name, never what you said or your key.

**Voice commands (`main.py`)**:

| Say | What happens |
|---|---|
| "remember that …" | Saves that note right away (`openhome-note-…`) |
| "what do you remember about …" | Asks Hindsight (reflect) and gives a one- or two-sentence answer |
| "forget …" | Finds the closest memory, reads it back, asks you to confirm, then deletes it |
| "hindsight status" | Says which server and bank it's using and how many memories are in it |
| "pause memory" / "resume memory" | Stops or restarts automatic saving. Recall keeps working while paused |

## Example Conversation
> **User:** "Remember that my sister's birthday is March 3rd."
> **AI:** "Got it. I'll remember that."
>
> *(a week later)*
> **User:** "What should I get my sister?"
> **AI:** "Her birthday's coming up on March 3rd. Want some gift ideas?"
>
> **User:** "What do you remember about my sister?"
> **AI:** "Her birthday is March 3rd."
>
> **User:** "Forget my sister's birthday."
> **AI:** "I found this: User's sister's birthday is March 3rd. Should I delete it?"
> **User:** "Yes."
> **AI:** "Done. It's forgotten."

## Privacy, Cost and Limits
- **A speaker talks out loud.** Remembered facts can come up in front of whoever is in the room. If that matters, use a bank that holds only speaker memories, and say "pause memory" for private talks.
- **Cost:** every save makes Hindsight run its own fact-extraction, which uses your Hindsight account (Cloud credits, or your own LLM key if self-hosted). Saves are batched once a minute, and short or empty turns are skipped.
- **Forget works per source.** Hindsight deletes whole documents rather than single facts. A note you saved by voice is deleted on its own. A fact taken from a conversation is deleted along with that minute of conversation, and the ability warns you first. Memories written by other apps can't be deleted from here; use the Hindsight dashboard.
- **Ambient memory takes a minute or two to show up.** OpenHome refreshes the context file every 60–90 seconds. For an instant answer, ask "what do you remember about …".