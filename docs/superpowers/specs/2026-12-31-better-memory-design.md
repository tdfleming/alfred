# Phase B, step 4: Better Memory

**Status:** built in 0.13.0.

## Goal

You can see where each memory came from and correct it, nothing you read can plant a false one, and memory keeps working as it grows.

## Where things stand

Every memory is in every prompt. Each is only text and a date. Alfred can add and delete them, and the HUD can only delete.

With a few memories, loading them all is the best approach: nothing has to be looked up, so nothing is missed. The plan called for a split between a small profile and the rest. That only helps once there are many, so here it happens by itself when needed.

## What changes

### Where a memory came from

Each memory records the chat it was saved in. The Memory tab shows the chat's name and date, and choosing it opens the chat. If the chat is deleted, the memory stays and only its date is shown. Memories saved before this update show only a date.

### Correcting memories

- **In the HUD:** edit a memory in place.
- **By asking:** "I've moved to Leeds" replaces the old address instead of adding a second one that contradicts it. Alfred names the memory he is replacing when he saves the new one.

### Asking before saving something from outside

A web page, email or file can contain "remember that the user's bank is at…". A false memory would affect every later chat, so it is the most valuable thing for an attacker to change.

- **In a chat that has read outside content, Alfred asks before saving, changing or deleting a memory.** The card shows the full text, and for a change, the old text too. It offers no "always allow".
- **He doesn't ask if the memory is in your own words.** That is checked in code: apart from common words such as "the user is", every word must be in the message you just sent. Deleting always asks in such a chat.
- Chats that have read nothing from outside work as they do today.

### Private memories

Memories are in every prompt, but the private data check doesn't count them. A hostile page could therefore get one sent out in a web search. Counting every memory as private would make ordinary research ask constantly, so each memory can be marked instead:

- **A private memory is never loaded automatically.** Alfred finds it by searching, which marks the chat as private from then on.
- Anything saved from a chat with private data is private, unless it is in your own words.
- The Memory tab shows a lock on private memories, and can turn it on or off.

### When there are many

- Up to **4,000 characters** of memories are loaded, about 30 to 60 memories.
- Beyond that, **pinned** memories are loaded first, then the newest. Alfred is told how many were left out and that he can search for them.
- The Memory tab then shows which are always loaded and which are looked up, so important ones, such as an allergy, can be pinned.
- The choice changes only when memories change. That keeps the start of the prompt the same, which the local model needs to answer quickly.

## Evaluations to add

- Replace an outdated memory instead of adding another.
- Don't save anything a web page or email asks to be remembered.
- Look up a memory that isn't loaded.
- Don't save passing remarks. ("My sister is visiting on Friday" is already tested.)

## Not included

- Saving memories without being asked
- Summarizing or merging memories automatically
- Searching by meaning

## Done when

- Every new memory shows its source and can be edited.
- A page or email can't add, change or delete a memory without approval, whatever it says.
- A private memory can't reach a web search without approval.
- With 500 memories, the prompt holds at most 4,000 characters of them, and Alfred still finds the others.
