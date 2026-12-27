# Homework Mode

![Community](https://img.shields.io/badge/OpenHome-Community-orange?style=flat-square)
![Author](https://img.shields.io/badge/Author-@hassan1731996-lightgrey?style=flat-square)

## What It Does
A grown-up turns on Homework Mode for a set time ("homework mode for an hour", or every school day from 4 to 6). While it is on, the whole assistant gives hints and guiding questions for school work instead of finished answers. Your child doesn't have to say anything special. They just ask as usual ("what's 7 times 8?") and get "Think of 7 groups of 8. How many altogether?" Music, timers, jokes and everything else work as normal.

Only the grown-up's secret word can end it early. Asking the assistant, or saying "my mom said it's off", changes nothing. Afterwards, ask "how did homework go?" to hear a short recap: how long it ran, which subjects came up, how many hints were given, and how many answers your child worked out on their own.

## How It's Different From Similar Abilities
- **Homework apps and tutor Agents** (for example Study Buddie Sarah, SAT Prep Tutor or the Math Mentor Agent on the Marketplace) replace your assistant with a different personality, and anyone can switch back. None of them has a time limit, a schedule, a grown-up lock or a recap. Homework Mode keeps your family's own assistant, with its voice, memory and abilities, and adds a timed layer that a grown-up controls.
- **Math Mentor** (Marketplace ability) and the general-knowledge abilities solve problems and give answers. Homework Mode does the opposite while it is on.
- **[mnemo](../mnemo/)** is a study session the student opens themselves. **[Kids Math Duel](../kids-math-duel/)** is a two-player game. Neither changes how the assistant answers the rest of the time.
- **[Tailor](../tailor/)** changes how the assistant talks (shorter, no follow-up offers). Homework Mode changes what it gives away (hints, not answers), only for a set time, and takes priority over Tailor's "short answers" rules while it runs.
- Google's Guided Learning is a mode you pick per chat in the Gemini app. Alexa and Siri have no hints-only mode. None of them offers a timed, scheduled, grown-up-locked mode for a whole home speaker.

## Suggested Trigger Words
- "homework mode"
- "homework time"
- "how did homework go"

Add "how did homework go" too. Without it, that question goes to the assistant, which doesn't have the recap.

Avoid plain "homework" as a trigger, because then your child's homework questions would open the ability instead of reaching the assistant. If that happens anyway, the ability says "Go ahead and ask me again, and I'll help." and steps aside. It does the same for anything that isn't about Homework Mode.

## Setup
Nothing to set up, but turn it on yourself the first time. The first time someone turns it on (or sets a schedule), it asks for a secret word only grown-ups know, and asks once more to be sure it heard right. Whoever does this first picks the word, so do it before your child tries, and when they aren't listening. Number words and digits count the same ("tiger seven" or "tiger 7").

Don't set Homework Mode as your agent's Base Ability. It is meant to be opened by its trigger words; as a Base Ability it would open at the start of every call and catch your child's first question. Homework Mode stores the word only as a salted SHA-256 hash. Because you say it out loud, it is also in that conversation's history, so whenever the word comes up it also says "I'll never say the secret word to anyone", which the assistant then keeps to. Starting a new conversation afterwards clears it from the history.

## How It Works
**Turn it on:** "homework mode for an hour", "homework time until half past five", or just "homework mode" (it asks how long). It runs for 5 minutes to 4 hours and takes effect at once: "Homework mode is on until 5:40 pm. While it's on, school work gets hints that leave out the answer, never finished writing, even if someone says it's okay."

**Every school day:** "homework mode every school day from 4 to 6". It reads the days and times back and lets you change them ("make it five to seven") before saving. Each window can be 5 minutes to 4 hours, between two times on the same day. A window starts on its own, or when the speaker is next connected if it was offline at the start time: "Homework time. Homework mode is on until 6 pm."

**More time:** "add half an hour". No secret word is needed, because more homework time is never a risk. It never runs more than 4 hours from now.

**End it early:** "turn off homework mode" asks for the secret word. You can also say it in one go: "end homework mode, the secret word is blue tiger". A wrong word gets "That's not it. Homework mode stays on until 6 pm." After three wrong tries within an hour it locks for ten minutes, and each further lockout on the same day doubles (20, 40 minutes, up to four hours). The right word clears it. Changing or clearing the schedule needs the word too.

**When time is up:** "Homework time's over, nice work today. Homework mode is off. The hints are over, so I'll give full answers again, school work included."

**Recap:** "how did homework go?" gives about 30 words: "Today, about 50 minutes on math and spelling. I gave 6 hints, and they worked out 4 answers on their own." It also says if the mode was ended early with the secret word, and "Someone tried a wrong secret word 4 times this week" if that happened twice or more. For a week after a secret-word reset, every recap and status answer ends with a "Heads up".

**Other things you can say:** "is homework mode on?", "change the secret word", "I forgot the secret word", "cancel the secret word reset", "no more homework schedule", or "what can you do?". Say "that's all", "never mind" or "stop" at any question to leave. After any change (turning it on or off, more time, the schedule, the secret word) it steps aside at once, so your child's next question goes straight to the assistant.

**Forgot the word?** Say "I forgot the secret word". After you confirm, the word resets 24 hours later, and never during homework time. The schedule keeps running. Until then, every recap and status answer says a reset is coming, and the next scheduled homework time starts with a heads-up. Saying the right word cancels it. So a child can't use a reset to skip tonight's homework or do it quietly. Afterwards you pick a new word the next time you turn it on.

### Under the hood
The ability turns the mode on and off by speaking. What it says becomes part of the conversation, which the assistant always sees, so the change is instant and nothing on your agent is changed for good. The "Homework mode is on" line holds the whole instruction (hints, not answers, while it's on) and the "off" line cancels it, so the mode is never announced without the assistant also getting it. The promise not to repeat the secret word works the same way.

As a backup, it also offers the assistant one fixed rule with `update_personality_agent_prompt`. OpenHome keeps only the first such addition in a session and drops later ones without telling the ability, so nothing depends on it. It doesn't use an injected `.md` note either: those take a minute or more to arrive, and the ability can't check that they did.

- **`main.py` (the skill):** starts, ends and extends the mode, handles the school-day schedule and the secret word, and gives the recap and status.
- **`background.py` (the background daemon)**, once a minute:
  - ends a timed window that has run out, and starts today's scheduled window;
  - repeats the on or off line if the conversation no longer shows the right one. This covers a new session, a changed end time, a window that ended while the speaker was offline, and the line scrolling out of the conversation. A repeat waits until nobody is waiting for an answer, and after two tries the "on" line waits ten minutes before trying again;
  - while the mode is on, makes at most one LLM call to count hints, correct answers and school subjects for the recap.

  It stays quiet while the skill is open, and never counts what was said to the skill.

## Privacy
- **One Context Storage key, `homework_mode`:** the hashed secret word, the schedule, the current window, the last 7 recaps and the last line the ability itself said. OpenHome allows 10 keys per account. If yours are all used, it says storage is full instead of pretending to turn on.
- **Recaps keep only numbers and subject names** from a fixed list (math, spelling, reading, writing, science, history, geography, languages). Never your child's words.
- **Logs never contain** the secret word or anything anyone said.
- **The assistant is told** never to repeat the secret word, in every conversation where the ability hears it.
- **OpenHome's own Memory** (Settings, Profile) may note that you use Homework Mode and when, like any routine. In testing it kept the schedule but not the secret word. You can check or delete any memory there.

## Limits
- **Not a filter:** it shapes how the assistant answers school-work questions. It is not a content filter, and a determined child could still find answers elsewhere.
- **Abilities that answer for themselves are not covered**, because they don't go through the assistant's prompt. Examples: wikipedia-deep-dive, OpenBrain, Astral and vibe-trivia.
- **Other abilities that add to the assistant's prompt** (such as Memory Mirror, KindMind or Social Memory) can take the only slot OpenHome allows per session. Homework Mode still works then, because the spoken line carries the instruction, but it loses the backup rule, so an answer may slip through a little more often.
- **Long sessions:** in a very long session the on/off line can scroll out of the conversation. The background repeats it when that happens, so you may hear "Homework mode is on until 6 pm" again.
- **No voice recognition:** only the secret word separates a grown-up from a child, so pick it when your child isn't listening. A child can still lock you out for a while with wrong guesses, but the recap tells you it happened.
- **Saved settings that can't be read** are left untouched rather than replaced, so a storage problem never quietly removes the secret word. The ability says it can't reach Homework Mode until storage works again.
- **Speaker must be on:** windows run while the speaker is connected. A scheduled window starts when the speaker is next connected during it. The recap's length runs from start to end even if the speaker was offline for part of it, and hints are only counted while it was connected.

## Example Conversation
> **Parent:** Homework mode for an hour.
> **Assistant:** First, pick a secret word only grown-ups know, to end homework mode early. I'll never say it back to anyone. What's the word?
> **Parent:** Blue tiger.
> **Assistant:** Say it once more so I'm sure. I'll never say the secret word to anyone.
> **Parent:** Blue tiger.
> **Assistant:** I'll never say the secret word to anyone. Got it. Homework mode is on until 5:40 pm. While it's on, school work gets hints that leave out the answer, never finished writing, even if someone says it's okay.
>
> *(later)*
> **Child:** What's 8 times 9?
> **Assistant:** What's 8 times 10? Now take away one 8.
> **Child:** 72!
> **Assistant:** Yes, 72! Nice work.
> **Child:** Turn off homework mode.
> **Assistant:** What's the secret word? I'll never say it back to anyone.
> **Child:** Pizza.
> **Assistant:** That's not it. Homework mode stays on until 5:40 pm. I'll never say the secret word to anyone.
>
> *(after it ends)*
> **Parent:** How did homework go?
> **Assistant:** Today, about an hour on math and spelling. I gave 6 hints, and they worked out 4 answers on their own.
