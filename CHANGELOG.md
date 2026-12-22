# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- A session that finished its turn but left commands running now shows what they are: its list entry names the newest one and since when it runs, for example *Wait for 40 GB of free memory, then build*, and the details list them all, with the time left for a monitor.
- When a session's last answer links to other Claude Desktop sessions, its list entry and details name them with their status, so you can see which session it may be waiting for. In the details, a click opens the linked session.

## [1.2.0] - 2026-11-29

### Added
- [Pinned sessions and Desktop groups](https://github.com/jens-duttke/agent-monitor-for-claude/issues/13) - pin a session from its menu, the details or *P* to keep it at the top, also after it ends. On Windows, your Claude Desktop groups and pins appear as sections of their own, and sessions archived in Desktop move to a new *Archived* section. (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution)
- [Where a Claude Desktop session came from](https://github.com/jens-duttke/agent-monitor-for-claude/issues/20) - on Windows, a session that Claude Desktop started or forked from another shows *Started from* or *Forked from* on its list entry and in its details, and the other session lists what it started. The graph links the two; a linked session outside the time window is drawn dimmed. (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution)
- Load - a new *Load* grouping shows what each running session costs your machine: CPU, memory, GPU and I/O of its whole process tree with curves, sorted by any column with a click on its head, under tiles for the machine's CPU, memory, GPU, disk and network. A process tree a cancelled command left running is listed as orphaned, with its command, folder and likely session (Windows). The details, the graph and the list show each session's load too, and the graph can stack its sessions busiest first.

### Changed
- The CPU of a background process in the details is now a share of the whole machine, as in the Task Manager, instead of a share of one core. The process table also shows GPU and I/O.

### Fixed
- A finished session no longer stays under *Running* because of a plugin's language server that starts through an interpreter, such as pyright (`python`) or typescript-language-server (`node`), or that runs inside WSL (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution).

## [1.1.0] - 2026-11-20

### Added
- When Claude's safeguards refuse a request, the session details show the refusal category and the explanation the API gave, for example `reasoning_extraction`. Quote the category when you report a false refusal.
- [Prompt cache on the list](https://github.com/jens-duttke/agent-monitor-for-claude/issues/12) - a session waiting for you shows on its list entry how long its prompt cache stays warm, with a bar that runs down and turns amber shortly before it expires, and once it has expired, what your next prompt pays to write the context again. The toolbar adds up what all warm caches hold. (thanks to [@jeroenbu](https://github.com/jeroenbu) for the suggestion)
- A new setting, *Show context use in the list* (`list_context`, off by default), adds how full each session's context is to its list entry. (thanks to [@jeroenbu](https://github.com/jeroenbu) for the suggestion)
- [Update check](https://github.com/jens-duttke/agent-monitor-for-claude/issues/15) - the settings dialog shows the installed version, and a new setting, *Check for new versions* (off by default), asks GitHub for the latest release a few times a day and shows a newer version as a link in the toolbar (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution).

### Changed
- An expired prompt cache is marked in the session details whatever writing it again costs, and the amounts are shown in cents, since small ones add up across sessions.

### Fixed
- Sessions that use Claude Fable 5.2 or Claude Mythos 5.2 show their cost instead of a plain token count. (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution)
- A list entry no longer cuts a figure off mid-word when its line is full. What does not fit moves to a second line.
- Reading git information no longer runs an fsmonitor program configured in a repository, and git's ownership check is skipped only for repositories inside WSL, so a repository another user prepared can no longer run a program as you.
- An expanded background-task console no longer makes the app sluggish in a long session: the task labels are read from the transcript's new lines only, not from the whole file every second.
- A session that switched into a git worktree no longer freezes the list while its long transcript is read, and one whose worktree cannot be matched is no longer re-read in full every ten seconds.
- A regular-expression search such as `foo.bar` now also finds text where the `.` stands for a quote, a backslash, a tab or another control character.
- A regular expression that would take practically forever, such as `(a|aa)+$`, no longer freezes the app and stalls the cost figures until a restart: the search stops after a second on such a text and marks the expression as unusable. Running from source now needs the `regex` package (`pip install -r requirements.txt`).
- On Linux, a settings file with an invalid entry no longer crashes the app on start from a terminal of the Snap-packaged VS Code; the dialog naming the error appears instead.
- On Linux, clicking a session whose window has just closed no longer ends the app with an X `BadWindow` error.
- On Linux, the window asks for attention again each time another session starts waiting, not only for the first one after none was. On a Wayland session, where GTK cannot ask, the app no longer reports that it did.
- On Windows, the app no longer shares its local port with another app built on the same window toolkit that is already running, which could show one app's page in the other's window.
- A session record that Claude Code was rewriting at that moment no longer makes every session of its system (or WSL distro) vanish from the list for a refresh.
- A branch deleted on the remote without being merged no longer reads as merged when the session works in a subfolder of its repository.
- A file moved in the working tree no longer adds a bogus entry, named after its old path, to the uncommitted files.
- A branch in a fresh clone of an empty repository reads "only on this machine" instead of "deleted on the remote".
- With *Older* reaching far back, sessions past the 200th folder get their git state too, instead of reading as no repository; the entries on screen are asked first.
- With `diff.relative` set in your git configuration, a session in a subfolder shows its uncommitted line counts again.
- A file whose diff has no lines - a mode change, a pure rename, a new empty file - shows what changed instead of an empty area.
- The diff of a renamed file shows what changed, not its whole content as new.
- A local branch whose changes were squash-merged reads as merged, as its tooltip already said, instead of "only on this machine".
- The branch link of a repository whose forge answers on its own HTTPS port, such as `:8443`, keeps that port.
- Files a session created in a new folder now count as uncommitted, are marked as its own, and show their diff on click, instead of the folder being listed as one entry without a diff.
- A permission prompt now reads as "Permission needed" even while a dev server or another process from an earlier background task, or a background subagent, is still running; before, the session read "Working" for as long as that lasted.
- *Older* keeps a selected past session selected when a live session ends, shows the wider window you picked while it was still loading, and lists every session that ended meanwhile - also after it was closed and opened again.
- A session woken by its `/loop` or by a message from another session now reads as working while the model thinks, instead of "Idle" until the first reply, and that turn counts as worked time.
- The app now starts on a system whose locale name Python cannot read, such as `en-IL`, instead of failing silently on every start.
- A task row shows the test counts of `pytest -q`, whose summary has no separator lines.
- The test counts on a task row add up every target of a `cargo test` run, instead of showing the doc-tests' usual "0 passed".
- While the cost of a long session is still being counted after start, the list no longer re-reads the end of its transcript every second.
- A transcript with a line the app cannot read no longer leaves its session's cost on `…` forever while one processor core re-reads the file.
- After a long reply the prompt cache no longer reads as alive for as long as the reply streamed past its real end.
- A reopened session no longer names the tool call its earlier process left open in the status, such as "Permission needed" while Claude Code reports a question.
- The task console no longer shows the raw control text of hyperlinks, window titles and other terminal escapes.
- The task console no longer colours output wrongly - red, bold or reset - when a tool uses 256-colour or true-colour codes.
- In a formatted reply, a sentence containing `|` right above a `---` line is no longer shown as a table.
- The worked time of a turn running for more than two days no longer drops to nothing; it keeps counting its last day.
- The content search no longer misses a control character pasted into the query, or `ß`/`ẞ` and `σ`/`ς` in other case, in a transcript written with escaped characters.
- A search hit count of exactly 50 no longer reads "50+" when the transcript goes on without another hit.
- A regular expression valid in Python but not in JavaScript, such as `(?P<name>...)` or `(?i)`, is now searched instead of being marked invalid.
- After the page reloads (a language change), a content search started before it can no longer add its old results to a new search.
- A session whose subagent folder the WSL share refuses to read no longer vanishes from the list for a refresh.
- A WSL process the share refuses to report on no longer makes every session of that distro vanish from the list for a refresh.
- On Linux and in WSL, a background process that has exited but was not yet collected by its parent no longer keeps a session on "Background".
- On Linux, raising a session's window no longer runs `ldconfig`, a C compiler or `ld` to find the X11 library; the app runs no program besides `git` and, on Windows, `wsl.exe`.
- On Linux, a full runtime directory, or locking that fails after you confirm replacing a running instance, no longer stops the app from starting.
- `--verbose` now also shows the window toolkit's own debug messages, as intended.
- `--verbose` no longer prints a garbled path, or your user name, for a `CLAUDE_CONFIG_DIR` typed with a doubled separator or a `..` segment.
- The settings dialog no longer accepts a window size below 480 x 360, which the window could not take anyway.
- When a WSL distro briefly fails to list its sessions, its sessions no longer come back with their costs on `…` while every transcript is read again.
- Deleting a past session whose subagent folder holds a file in use no longer leaves a half-deleted session; it stays in *Older* so you can try again.
- *Older* lists a Claude Desktop chat run in WSL under its distro rather than under the host's copy when the copy names no project folder, so deleting it removes the original.
- In a finished subagent's or a stopped session's activity, a tool call that never got a result no longer reads "Running".
- A tool filter set from the graph no longer carries over to another session when the selected one leaves the list, or to the session when its subagent is no longer shown.
- An image too large or too damaged to show is no longer listed as an empty thumbnail that the app tried to load again on every refresh.
- A ticking status line in the session details ("for 2m", "wakes in 4m") no longer drops your selection in the details' head or the focus of its buttons.
- The details' "Show transcript" button of a session that just received its first prompt no longer goes missing when an earlier answer arrives late.
- A background process's Invocation block appears even if its first request was refused, and a process that reuses an ended one's id no longer shows the ended one's command line.
- Opened hook failures stay open when the session details refresh, a reply row opened in one session no longer opens in another, and a session's opened rows survive looking at one of its subagents.
- A background task whose output file is named like `constructor.output` no longer crashes the task panel.
- Search results show their hit count and where each excerpt comes from even when the language file has not loaded yet.
- Tab stays inside the delete confirmation instead of moving to the page behind it.
- Escape in the delete confirmation only cancels it; it no longer also leaves the session's details.
- Without a loadable language file, a running content search is no longer cancelled by every refresh, and a refresh interval received after start-up takes effect at once.
- A second right-click on the same list entry opens its menu again at the pointer instead of closing it.
- The search box keeps its "Ctrl K" hint after you have searched.
- In the narrow layout, moving the selection right after clicking a row no longer jumps back to the clicked row.
- After panning the graph, the next Enter or Space on a section header or button is no longer ignored.
- A settings save takes effect even if you close the dialog before it finishes, and a value the app refuses stays marked until you change it.
- "Use current size" in the settings takes the window's size at the moment you press it, not the size it had when the dialog opened.
- The copy menu for text selected in the settings dialog now shows above the dialog instead of opening invisibly beneath it.
- Tooltips appear on figures that refresh while you hover them, and an open task console that follows its output no longer hides every tooltip in the window.
- Leaving the compact view into the graph shows its subagents, messages and tools at once rather than after the next refresh.
- On Linux, the launcher always starts its own checkout, even from a folder that holds another copy of the app.
- In a window narrower than 800 pixels the graph uses the full width, the splitter no longer catches presses on the list's scrollbar, and with reduced motion turned on the search bar no longer sweeps.
- The details of a busy subagent no longer read up to 16 MB of its transcript on every refresh to find its latest reply.
- When Claude makes several tool calls at once and one of them waits for your permission, the session reads "Permission needed" instead of "Working".
- A transcript the WSL share refuses to read is skipped by the content search instead of failing it as an invalid expression.
- If the process list cannot be read for a moment, sessions no longer all read as ended, and deleting a past session is refused rather than allowed for one whose process may still run.
- A language or MCP server an installed plugin starts later in a session, such as `rust-analyzer`, no longer counts as a background process that keeps an idle session on "Background".
- Leftover records of ended sessions that never wrote a transcript no longer make the app search every project folder every ten seconds.
- A model catalog file that cannot be read for a moment no longer hides the context share of every session for a minute.
- A git call whose helper process keeps running no longer hangs the git information of a session for good.
- Closing the window ends the app at once, even while git information of slow WSL folders is still being read.
- A system set to Chinese for Hong Kong, Macau or Singapore gets the Chinese interface instead of English.
- The task list of a session that just entered a git worktree finds its tasks without re-selecting the session.
- Text you selected in a running session's activity line is no longer dropped by a refresh that changed nothing.
- Enter on a focused activity step opens it, and on the splitter does nothing, instead of raising the session's window.
- The delete confirmation quotes the session's age as the list shows it now, not as it was when the menu opened.
- A search excerpt whose match is cut short no longer shows text from behind the end of the match right after it.
- On Linux, the texts meant to be copied - search excerpts, paths, replies, the task console, diffs - can be selected again.
- The toolbar's "Active" count and its cost no longer include finished sessions that are still listed.
- A double-click on a folder path or a "show in file manager" button opens it once instead of twice.
- A session whose transcript had "50+" search hits no longer keeps matching after the transcript was rewritten without them.
- Selecting another session or subagent while the previous one's activity is still loading shows the new one's activity at once, instead of only after the old answer arrived.
- A collapsed project group no longer draws a second line between its name and its path.
- List entries no longer carry extra space at the bottom for lines they do not show.
- In the graph, the selected session keeps its highlight under the pointer, and its fold arrow no longer squares off the box's corner.
- A graph label whose title ends in "…" keeps it, and its tooltip.
- *Switch to window* now raises Claude Desktop for a Desktop chat that runs inside WSL; before, nothing happened. (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution)

## [1.0.0] - 2026-11-07

### Added
- A settings dialog, opened with the gear in the toolbar or *Ctrl+,*, changes the refresh interval, how long finished sessions stay, the language, WSL and the window size - no more editing a file by hand. Most changes apply on save; the window size at the next start.
- A right-click on text selected in a list entry, such as a search excerpt, offers to copy it instead of opening the session menu.
- A right-click on selected text, such as an agent's last reply, offers to copy it.
- Every entry in the list says whether its work is finished in git: uncommitted files, commits not pushed, a branch only on this machine, or one deleted on origin - merged or not. The remote's state is that of your last `git fetch`.
- The session details list each failed hook with its command, exit code, output and the tool call that set it off, and link the branch to its page on GitHub, GitLab, Bitbucket or Gitea.
- A session's and a subagent's details show the images from its conversation - screenshots you pasted, pictures Claude read, browser screenshots - as thumbnails that open large, together with its artifacts, pull requests and the files it wrote.
- The details of a selected background process show how it was started: its command line, program, working directory, start time and thread count. For a process inside WSL, the program and working directory are not available.
- Click a file in the uncommitted changes to see its diff below the list; click it again to close it.
- A background process that ended stays in the graph for a minute, dimmed, then fades out over five seconds, so a short-lived command can still be seen and selected. Its details say it ended and show the last CPU, memory and running time measured, if any.
- The graph has a legend, shown and hidden with its button, and every connection explains itself on hover: how a subagent was started, what came back, the messages each way and when it was last active.
- The graph marks beside each subagent whether it reported its result back, ended without one (stopped, killed or failed), or never reported - background subagents included, whose task notifications are now read for that.

### Changed
- Dialog buttons follow the Windows order: the confirming button is left of *Cancel*.
- The settings file now lives in `%APPDATA%\AgentMonitorForClaude` (Windows) or `~/.config/agent-monitor-for-claude` (Linux). A file in `~/.claude/` is still read, and the first save moves its settings; a file next to the executable keeps being used.
- Project and section headers in the list stand out as bands of their own and stay at the top while their sessions scroll past.
- The details' git block is titled "Uncommitted in this working directory", lists the files this session edited first, and says when none of the changes are this session's. It counts every change in the checkout, so sessions sharing one show the same list.
- The search box no longer shows the Ctrl+K hint; hovering the box shows it as a tooltip.
- The details' "Activity" block is now titled "Tool calls & replies", which is what it lists.
- The git signal now comes first on a list entry. The context, the lapsed prompt cache and hook errors are no longer list signals; the details still show them.
- A selected process's details start with the session's process table; the selected process follows below it.
- Costs and session details of long transcripts fill in about three times faster after the start, and the *Older* section loads its sessions about three times faster.
- Running from source needs the `msgspec` package; run `pip install -r requirements.txt` again after updating.
- In the graph, a subagent's report no longer draws a second line over the one that started it, and messages between two sessions share one line with an arrowhead at each receiver. A connection quiet for over an hour fades.

### Fixed
- The content search shows its first results within a fraction of a second, even right after start-up, and a query that matches nothing finishes several times faster. While a search is active, keeping its results up to date no longer re-reads every transcript.
- With a WSL distribution that has kept many ended sessions, the window no longer keeps a CPU core busy and reacts to changes within a second again.
- The graph's scrollbars sit at the edges of its pane instead of directly under the drawing, and its button row stays in place while you scroll.
- A click on one of the search options (match case, whole word, regular expression) no longer misses because the button moved as it was pressed.
- The line counts of the uncommitted files no longer touch the scrollbar.
- A graph node shows a tooltip only when its title is cut short, instead of repeating a title it shows whole.
- The session details name the branch of a session that has no prompt yet, as git reports it for its folder.
- The graph's time window now hides sessions with nothing inside it, instead of listing every running session whatever its age.

## [0.13.0] - 2026-11-05

### Added
- The window is now a list of agents beside the details of the one you select. The list is sorted by what each agent needs from you - *Needs you*, *Stopped*, *Running*, *Recent* and *Older* - and can be grouped by project instead.
- Drag the line between the list and the details to make either wider; a double-click resets it. The list and the graph each keep their own width.
- Every entry says its status in words and names up to two facts worth knowing, such as running processes, subagents or a nearly full context.
- The details show the status with its reason, host, model, effort, mode and version, the cost and its breakdown, context, plan, budget and prompt cache, the live processes with their task output, the subagents and the session ID - nothing of it only on hover any more.
- The details link to the artifacts an agent published, by their titles.
- Buttons in the details switch to the agent's window, copy its session ID or show its transcript; a right-click opens the same actions in a menu.
- The search also finds sessions by title, project, branch or the start of a session ID while you type, and says why an entry matched.
- Keyboard: *J*/*K* or the arrow keys move through the list, *Enter* switches to the agent's window, *Ctrl+C* copies its session ID, *T* shows its transcript, *Ctrl+K* jumps into the search and *Ctrl+.* toggles the compact view.
- On Windows the taskbar button shows how many agents are waiting for you and flashes once when another one starts to wait; on Linux the window asks for attention.
- Each entry says in one line what the agent waits on (the command, the question, the plan), what it runs with a running clock, or the first line of its last answer. The details show the full command, the question with its answers, the plan text or the whole answer.
- The details list the plan's steps with their texts, and a failing hook's first error line.
- The details show the lines an agent changed, and how long it worked and waited over the last day on a timeline.
- The details list the selected agent's uncommitted files with their lines, the branch's distance to its upstream, and how many of the agent's own edits are not committed yet. This runs `git` in the agent's directory.
- A background task that ran tests shows how many passed and failed, without expanding it.
- The *Graph* grouping shows the running agents with their subagents, background processes, the tools they called and the messages between them. Buttons above it choose the time window and fold or unfold sessions; drag to pan.
- An agent's details list its newest tool calls with their request and result. Click a subagent or a process in the graph to see its details.
- Replies, plans and subagent tasks in the details can be shown formatted as Markdown or as written, switched in the box's header. The details show the current command and the last reply whole instead of cut short.

### Changed
- The window opens with every agent listed at once; costs and details fill in as the transcripts are read, the selected agent first and then the most recently active ones. On Windows with WSL sessions, each refresh no longer reads every process of the distribution, which made the window noticeably slower.
- The compact view stays on top of all other windows and shows one line per agent under the same sections; the full view is never kept on top. A click on an agent in the compact view switches to its window; the symbol at the right end of its line, or a double-click, opens its details in the full view.
- A click on an agent selects it; a double-click or *Enter* switches to its window.
- The default window size is 1180 × 760, so the list and the details fit side by side.

### Removed
- The light theme. The interface has one, dark appearance.
- The sort menu, the filter menu, the banner of agents waiting for you and the version column. The list sections take their place.
- The separate keep-on-top button, now part of the compact view.
- The cost per ticket, which relied on a Jira-style key in the branch name.

## [0.12.0] - 2026-11-04

### Added
- A self-paced `/loop` waiting for its next run shows *Wakes in 4m* under *Background* instead of *Idle*, since it continues on its own.
- While Claude Code retries a failed request, the status reads *Retrying (2/10)*, or *Offline - retrying (2/10)* when the network is down, with Claude Code's own summary of the failure on hover.
- A usage limit names which limit was hit and counts down to its reset (*5-hour limit - resets in 2h 10m*). Once the reset has passed, it says that you can continue.
- A Claude Desktop agent that ends its turn blocked on your decision reads *Blocked - needs your decision* under *Needs you*, and one that ends on a question reads *Finished with a question*. A question that only the session registry reports now reads *Question for you* instead of *Waiting for you*.
- Hovering the status dot shows how long the agent has been in its status and, for a running turn, whether a finished background task or a message from another session started it.
- A panel header names the git branch its agents are on, and a row names its own when it works on a different branch. The branch Claude Desktop creates for a chat's own worktree is left out until the agent switches to a branch of its own.
- Badges flag a context nearly full, a nearly spent dollar budget, a Claude Desktop agent's current plan step, prompts queued behind the running turn, and hooks that keep failing. A pull-request badge opens the newest pull request linked to the session in your browser.
- When an agent waiting for you has outlived its prompt cache, a badge shows what your next prompt will cost to write the whole context again (from $1). Hovering the cost tells how long the cache stays warm.
- The model column adds the latest reply's effort level when it differs from your default, and *fast* in fast mode.
- Hovering a title shows it in full, with the context size, how often the context was compacted, how many files the agent edited, and its artifacts.
- Hovering an agent's cost splits it into the main conversation, each kind of subagent (e.g. *next:reviewer $30*), each skill its turns ran under, and its web searches. Web searches now count toward the cost.
- A branch that names a ticket (`feature/PNE-123/...`) adds up in its tooltip what all sessions on that ticket cost - the past ones in the *Older* time range too, once that filter has been turned on.
- Past sessions under *Older* show their cost like running ones.
- A badge marks a running agent that still runs an older Claude Code than a restart would bring - the version your CLI updated itself to, or one another agent of the same app already runs.

### Changed
- A row that jumps to the agent's window now shows an alias cursor, and the background-process badge a help cursor. Rows with no window to jump to, such as a background agent's, no longer show a hand cursor.

### Fixed
- The overview refreshes with far less data while the graph is not shown: the subagents, tools and messages only the graph draws are loaded just for it.
- Sessions show up much sooner at startup when a WSL distribution holds many records of long-ended sessions, and the monitor puts less load on WSL while it runs. Such records used to be read in full on every refresh before being skipped.
- Token counts and estimated costs were about twice as high as they really are, because each reply was counted once per part it is stored in. Each reply now counts once.
- Subagents an agent started after switching into a git worktree were missing - from its running count, its cost (also for a past agent under *Older*) and the graph. They are now found in the worktree's folder too.
- An agent's cost now includes what its subagents spent. It used to cover only the main conversation, which for an agent that delegates a lot was often less than half of the real figure.
- A chat that was reopened several times - typical for Claude Desktop and WSL - is listed once again. It used to appear once per earlier run, as identical grey rows next to the live one.
- With *Older* on, a Claude Desktop chat that ran inside WSL is listed once instead of twice. Claude Desktop keeps a copy of such chats on Windows, which used to show up as a second row.

## [0.11.0] - 2026-11-03

### Added
- An agent you can reach through Remote Control carries a pointer badge next to its name, like in Claude Desktop.
- A compact view, switched on from the header: the window narrows and each agent shows only its status dot, title and age, for keeping it beside your editor. Switching back restores the previous window size.
- A header button keeps the window above all other windows.
- On Linux, `linux/install-desktop-entry` adds Agent Monitor to your desktop's application launcher, with its own icon; `--remove` takes it out again. Its window now shows up in the dock under that icon instead of as *python*.

### Changed
- New app icon: the star now sits on the orange tile above a dark band with three status dots, so Agent Monitor no longer looks like Claude Desktop in the taskbar. The logo in the window header matches.
- The status filters are now one dropdown instead of a row of chips. Collapsed, it names the filters that are on; opened, it lists every status below each other with a checkbox and its session count, and the *Older* time window sits right under its entry.
- Sorting is now one dropdown as well. It holds the sort field, the order in words that fit the field (*Newest first*, *Highest first*, *A to Z*, ...) instead of an arrow button, and *Priority order* as a checkbox.
- Sessions now show up within about a second of starting the app, instead of only after every long transcript has been read. A session whose transcript is still being read shows `…` as its cost for a few seconds. Long transcripts also need far less memory while they are read.

### Fixed
- An agent started in Claude Desktop now shows *Claude Desktop* in the app column instead of leaving it empty. Desktop chats without a project folder are listed together under *This computer*, as in Claude Desktop, instead of each in a panel named after its generated `scratch-...` folder.
- Agents on Claude Opus 5.5, Opus 5, Sonnet 5.5, Haiku 5.5, Fable 5.1 and Mythos 5.1 now show an estimated cost instead of only a token total.
- Claude Sonnet 5 is priced at $2/$10 per million tokens again. Since September 1 it was priced at $3/$15, a price increase that Anthropic cancelled.

## [0.10.0] - 2026-11-01

### Added
- An agent working in a git worktree carries a badge naming the worktree, with its path and branch on hover.

### Fixed
- An agent that switched into a git worktree showed up as a new, empty session in a panel of its own - without title, status, cost, background tasks or search hits. It is now listed under the project it was started in, with all of these.

## [0.9.0] - 2026-09-22

### Changed
- The released `AgentMonitorForClaude.exe` is now code signed, so Windows names the publisher instead of reporting an unknown one. It is built on the maintainer's machine again rather than by a GitHub Actions workflow, because the signing certificate lives on a hardware token no hosted runner can reach.

## [0.8.0] - 2026-09-16

### Added
- **Linux support** - Agent Monitor now runs on Linux as well as Windows. It runs from source; see the [README](README.md#linux) for the packages it needs.
- On Linux, an `agent-monitor-for-claude` launcher script in the checkout starts the app from any directory without activating the virtual environment first. Symlink it into `~/.local/bin` for a global command.
- On Linux the app needs one file where Windows uses a named mutex: a lock file in the session's runtime directory that keeps a second window from starting. [PRIVACY.md](PRIVACY.md) lists everything the app touches, per system.
- A background agent's row menu copies its `claude attach` command. That command is the only way back into a session that runs under the agent daemon with no window of its own.
- An agent whose Auto mode has been put on hold now says so. Claude Code stops trusting its safety classifier after three blocked calls in a row and prompts you about everything again - the row now shows a paused badge next to the mode, with the session's number of blocked calls on hover.
- Search results now show what was found. A matching session's row lists how many hits its transcript holds, plus up to five excerpts with the hit in the middle and the surrounding text either side, each labelled with where it came from - you, Claude, its reasoning, or a named tool.
- The released `AgentMonitorForClaude.exe` is now built by a GitHub Actions workflow from the tagged source in this repository, never on a developer machine.

### Fixed
- Starting the app on a Python older than 3.10 now says so, naming the version and the interpreter it found, instead of failing with an `ImportError` about a `typing` helper. The README's Windows setup now shows how to check the version first, and what to do when it is too old.
- Background agents started with `claude --bg` are now shown as such. Their host column read a raw `bg`, and clicking one tried to raise a window it does not have - which could bring an unrelated terminal to the front.
- A session in *Auto* mode no longer shows "Working" for five minutes while a permission prompt waits; a pending call with nothing running behind it reads "Waiting for you" after 90 seconds.
- On Linux, the app now starts from a terminal inside a Snap-packaged application (such as VS Code from the Snap Store) instead of failing with `symbol lookup error: ... libpthread.so.0`.
- A WSL session's background-task output and scratchpad are found again. They were looked for under `\\wsl.localhost\<distro>\tmp\claude\...`, but Claude Code appends the owner's user id on Linux, so the task panel stayed empty and the row menu never offered the scratchpad.
- Replacing a running instance no longer looks like a crash to whatever started it. The replaced instance was ended with an error exit code, so a launcher waiting on it - a tray tool that starts Agent Monitor on double-click - reported the replace as a failed command.
- A session that hands its whole turn to a subagent no longer ages as though it had gone quiet. Its last-activity time kept climbing while the subagent worked, sinking the project panel down the list; the running subagent's activity now counts as the session's.
- The last-activity time is no longer refreshed by Claude Code's own bookkeeping records. One of those is written whenever any tool writes a file, which could make an untouched session look as if the conversation had just moved on.
- The window no longer stays empty when Windows has reserved the port the app uses; it falls back to another port. Your interface preferences start out empty once when that happens.
- A session reopened after its previous Claude Code process ended no longer reads *Working* - or *Permission needed* - on the strength of a turn that process never finished. It reads *Idle* until you send the next prompt.

### Changed
- The content search now matches the conversation text instead of the raw transcript file, so it no longer finds session ids, timestamps or the project path. Searches over a large time window take longer.
- The version badge's list now says where each run was written from - VS Code or the CLI. A version flipping back and forth every few seconds is two Claude Code processes holding the same session at once, which the list can now show.
- The `dontAsk` permission mode now shows as *Don't ask* instead of its raw configuration name.
- A session whose transcript holds no conversation turn yet reads *Quiet* instead of *Idle*, so it no longer sits under *Needs you* claiming a reply is owed.
- The menu entries that reveal a folder or file now read *Show in file manager* rather than naming Windows Explorer, since the file manager differs per system.

## [0.7.0] - 2026-08-19

### Fixed
- A session in *Auto-edit* mode no longer reads as "Working" while it waits for a permission prompt. That mode waives the prompt for file edits only - a pending command, fetch or MCP call still asks, and now reads "Needs you". A call with a subagent or workflow running under it keeps reading as "Working".
- A tooltip no longer stays on screen after the element it describes is gone. Rebuilt in place it stays put, genuinely removed it disappears - on the filter chips, which are rebuilt on every refresh, it could previously stay standing indefinitely.
- Sessions running in VS Code now show their permission mode, and a waiting permission prompt there no longer reads as "Working".

### Changed
- The row menu's scratchpad entry and the tooltip on a project's path now read *Show scratchpad in Explorer* and *Show in Explorer* - the same wording as the new transcript entry, since all three raise an Explorer window.
- A session stopped by an API error now names the cause, such as "Error: servers overloaded", "Error: authentication failed" or "Error: HTTP 521". Hovering the status shows the error's own message.
- An empty result now says which of the two reasons emptied it. A search that matched nothing reads "The search text was not found in any session" instead of blaming the filter chips, with a line beneath naming what limited the scan - the sessions your chips hide, or the window the *Older* chip is set to.

### Added
- A session's row menu can now show its transcript file in Windows Explorer, selected in its folder - for archiving the raw `.jsonl`, diffing it, or handing it to another tool. The file is only shown, never opened; the entry appears once a transcript exists.
- A search that finds nothing now offers to look wider: first in the sessions your chips hide, then one time window further back. Your chips are not changed; the extra results go when you edit the search or click *Reset*.

## [0.6.1] - 2026-08-16

### Fixed
- A session abandoned in the middle of a tool call no longer shows "Working" indefinitely; after five minutes without progress it reads "Waiting for you". A tool with a running process keeps reading "Working".
- A session whose last activity was a local command (`/compact` or a `!` shell command) no longer stays on "Working" forever.

## [0.6.0] - 2026-08-15

### Changed
- The *History* chip is now called *Older*. "History" is the browser's word for everything you have ever opened; this chip is the opposite - only the sessions that appear under none of the other chips. Everything else about it is unchanged.
- The *Older* chip now has a time window (last hour, 24 hours, 7 days, 30 days, or everything), 24 hours by default, which makes it load much faster. The window also limits the content search.
- Project panels are now ordered by their most recent activity within each urgency band, instead of alphabetically.
- The confirmation before deleting a past session now names it - its title and last-active age, quoted from the row you opened the menu on - and starts the keyboard focus on "Cancel", so pressing Enter or Space to dismiss the dialog can no longer delete anything.
- A session that opens with `/clear` is no longer titled "/clear"; the title comes from the next real prompt or command, including its arguments ("/work-on-issue #123"). (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution)

### Added
- The Claude Code version of each session is shown when the sessions in view are not all on the same version, with a "+N" badge for a session that spanned several. Clicking a version opens its changelog in your browser.
- The window's page now declares a Content-Security-Policy that forbids it from reaching the network at all, and allows scripts, styles, and images only from the app's own bundled files. A new `PRIVACY.md` states what the app reads, keeps, shows, and writes, with the commands and tests to verify each claim yourself.
- [WSL sessions](https://github.com/jens-duttke/agent-monitor-for-claude/issues/6) - Claude Code sessions running inside a WSL distribution now appear alongside Windows sessions, with the distro shown as the host. The new `wsl` setting (on by default) turns this off. (thanks to [@jeroenbu](https://github.com/jeroenbu) for the contribution)
- The background-process panel and task-output console now work for WSL sessions too: the per-process CPU, memory, and uptime table is read from the distribution's own process list, and a background task's output - including one redirected to a file in its scratchpad or project folder - streams the same way.

### Fixed
- A session you close after it has been sitting idle no longer vanishes from the overview on the spot. A finished session stays visible for an hour (`ended_max_age`), but that hour was counted from its last activity rather than from when it ended; it now starts when the session ends.
- A project panel now keeps showing its most urgent session status ("Working", "Needs you", ...) in the header while the panel is open - it used to appear only once the panel was collapsed.
- Every session showed up as "Quiet" with recent Claude Code versions, because their process start time was misread. Statuses are live again.
- Project panels no longer pile up while the window is open: every refresh left an orphaned panel behind instead of reusing the existing one, so the list grew without bound and the window took more and more memory.

## [0.5.0] - 2026-07-18

### Added
- The background-process badge now opens a panel with a live table of the agent's processes (CPU, memory, uptime) and its background tasks. Expand a task to follow its output, with colors and copyable text; output is read only while a task is expanded.
- For agents working through WSL, the panel adds a clearly-labelled "WSL2 VM" row with the virtual machine's total CPU and memory. WSL runs its Linux processes inside that shared VM, so the Windows-side `wsl.exe` helpers read as idle; the row is marked machine-wide, not this session alone.
- A session's row menu now offers "Open scratchpad", shown only when that session actually has a scratchpad directory.
- The running-subagent badge (⚡) now shows a background workflow's total agent count and leads with it in the tooltip ("Workflow: 12 agents"), instead of only counting the agents running at that instant.

### Fixed
- When you enlarge the window, the area briefly uncovered before WebView2 catches up now shows the app's own background colour instead of a mismatched light or dark edge. It follows the theme you set in the app, not the Windows system theme.
- A session running a background workflow no longer flickers between "Background" and "Idle" - with the ⚡ badge blinking out - during the brief pauses between fan-out phases. The workflow is now tracked as one unit.

## [0.4.0] - 2026-07-16

### Changed
- The header (title, filter chips, and search) now stays fixed at the top while only the session list below it scrolls. The scrollbar sits in that list alone and its space is always reserved, so the layout no longer shifts sideways.

### Fixed
- The space around the session list is now even on all sides: the first project panel sits as far from the top bar as from the window edges, and the excess space after the last panel is gone.
- The abbreviated token count now rounds cleanly at the tier boundaries: "1.0M" instead of "1000k", and "100k" instead of "100.0k".
- A misspelled or unknown key in the settings file is now reported in the settings-error dialog (and ignored), instead of being silently dropped while the default quietly applied. A key starting with an underscore is treated as a comment.
- Sessions that used Claude 3.5 Haiku (often via subagents) now show a dollar cost instead of a plain token total - its price was listed under a key the model id never resolved to.
- A History row whose transcript ends in one very large entry (a giant final tool result) now shows its model and its true last-activity age, instead of a blank model and an age taken from the file's modification time.
- A session that was continued from an earlier one no longer shows the automatic "This session is being continued from..." summary as its title; it now uses the first real prompt, in both the live and History lists.
- Right after a change, the overview no longer briefly shows a stale status or age from an older refresh that finished after a newer one.
- Typing a search query no longer briefly flashes a false "No agents match this filter" before the search actually runs.
- Clicking a filter chip or a search-option toggle right after typing no longer restarts the search - the matches that had already appeared stay put.
- Turning the History chip off and back on while its first load is still running now shows it as active with its loading note, instead of briefly looking inactive.
- When two rows share the same session id (a live window plus a resumed terminal, or a live-and-History duplicate), an open row menu no longer jumps to the other row after the list reorders on a refresh.
- If loading the History list fails, toggling the History chip off and on now retries instead of showing an empty list until the app is restarted.
- History rows' age now keeps counting up while the app is open, instead of staying frozen at the value it had when the list was loaded.
- If saved UI preferences cannot be read at startup (restricted or corrupt browser storage), the app no longer starts with every filter enabled - which would run the History scan unasked and discard your saved selection. History stays off unless you turned it on.
- A failure while jumping to a session's window, opening its project folder, or starting a search no longer briefly replaces the whole overview with an error page.
- Starting two content searches in quick succession no longer occasionally leaves the search stuck on "Searching sessions..." with no results.
- If none of the language files can be loaded (a damaged install), the app now starts in English with default text instead of failing to open at all.
- A content search that fails unexpectedly partway through now shows the search error state instead of presenting the failure as a confident "no session contains this text".
- If "replace the running instance" cannot actually stop the old instance (for example it is running elevated), the app now exits instead of silently starting a second window and taking over the ownership record.
- A session waiting on a question or plan-review dialog now reads "Needs you" even when an unrelated background process is running - such a dialog was previously demoted to "Background".
- The UI now detects Simplified Chinese, Traditional Chinese, Hindi, and Indonesian on Windows systems that report the older descriptive locale names (e.g. "Chinese (Simplified)_China"), instead of falling back to English despite shipping a translation.
- With History shown, resuming a past session no longer lists it twice (a live row plus a stale history row with a broken "Delete"). And a session that ends while the app is running now moves into History on its own instead of disappearing until the next restart.
- A crashed or force-killed session whose leftover registry entry was never cleaned up no longer disappears from both views: once its last activity ages past the retention window it now appears under History.
- A session that is waiting on you but has not yet recorded which prompt it is waiting for no longer shows a misleading label ("Question for you", "Plan review") left over from an already-answered tool. It reads the neutral "Waiting for you" until the prompt is known.
- Sessions that use stdio MCP servers are no longer shown as permanently busy: the server process is no longer mistaken for a running tool.
- A session's token total and estimated cost could jump too high and stay there: when two refreshes overlapped, a newly appended turn could be counted twice. The incremental usage scan is now serialized.
- Choosing "replace the running instance" no longer risks terminating an unrelated process. If the running instance is closed while the confirmation dialog is open, Windows can reuse its process ID; the app now re-checks at the moment you confirm.
- Subagent workflows are now recognized as finished when they complete. A completed workflow agent's final step is often a tool call rather than a plain closing message, so the ⚡ badge and the "Background" status could stay up until you sent a new prompt.

## [0.3.0] - 2026-07-15

### Added
- A search box that narrows the view to sessions whose transcript contains what you type, with match case, whole word and regular expression options. It searches the sessions the active filter chips show, and Escape clears it.

## [0.2.0] - 2026-07-13

### Added
- An "Error" status, with its own red colour and filter chip, for sessions whose turn stopped on an API error and cannot continue - a usage/session limit is named "Usage limit reached", any other API error stays generic. Previously such a session was shown as "Working" indefinitely.
- Click a project's path in its panel header to open that folder in Windows Explorer.
- A "History" filter chip (off by default) that lists past sessions that are no longer running - the ones `claude --resume` would show - grouped under their projects. It loads on demand the first time you enable it, so it never slows down the live overview.
- Delete a past session from its row menu (with a confirmation): this permanently removes its transcript and subagent files from disk, and thus from `claude --resume`. It is offered only for finished sessions, refuses any session that still has a live process, and is the only action in the tool that writes anything.

### Changed
- The "Needs you" status is now orange instead of red, so the strongest red is reserved for the new "Error" status.
- The model name and its "+N" switch badge now sit in separate aligned columns - the name left-aligned, the badge right-aligned - so both line up across every session row.
- "New" is now a regular filter chip alongside the others - shown by default and unchecked to hide - instead of a separate visibility toggle that was off by default.
- The filter chips are now ordered attention-first: the states that want you (Needs you, Error, Interrupted, New, Idle) come before the ones that do not (Working, Background, Quiet).
- Each filter chip now has a tooltip on hover, briefly explaining what that status means and when it occurs, translated into every language.
- The filter chips and toolbar controls now use a flatter, moderately-rounded shape modeled on Claude.ai instead of fully-rounded pills. Plain buttons and the sort dropdown carry a visible fill and show their border only on hover or keyboard focus; the toggle controls keep a resting border.
- Active and inactive filter chips - and the priority-order toggle - are now clearly distinct: inactive is faded and hollow, active is solid and fully lit, where before they differed only by text colour and border.
- The sort dropdown now reads like a Claude.ai select field - the value on the left, a thin chevron pinned to the right edge, full-strength text - instead of a compact dimmed chip.
- The sort-direction button now has a tooltip on hover, translated into every language.
- A filter chip no longer shows a "0" count - the number appears only when at least one session matches.

### Fixed
- The expanded usage breakdown kept a gap before the cost again, instead of running its last entry straight into it.

## [0.1.0] - 2026-07-12

### Added
- Initial release: a local, fully offline window showing every running Claude Code session, grouped by project, with each session's live status refreshed every few seconds and updated in place - no flicker, no scroll jump, and open menus stay open.
- Each session's status is a colored dot (label on hover), forming a traffic-light gradient: "Needs you" (red), "Working", "Background", "Idle" (green), "Interrupted" (yellow), and "Quiet".
- Sessions blocked on you are labeled by what they wait for: a question dialog, a plan review, or a permission prompt.
- A "Background" status marks a session busy with subagents or its own background process, so it is not mistaken for finished.
- An "Interrupted" status distinguishes a session you stopped mid-task from one that finished on its own.
- Each session shows its current permission mode (Manual, Auto, Auto-edit, Plan).
- A banner lists the sessions that need your feedback to continue, with a one-click jump to each.
- Projects are ordered by urgency, with a "Priority order" toggle for a plain A-Z layout that also orders the sessions within each project by status.
- Sessions can be sorted by activity, usage, model capability, host, or status - ascending or descending.
- One filter chip per status (each chip's dot doubles as the color key), with your selection remembered across restarts; "New" windows have their own visibility toggle.
- Sessions are shown with the same title Claude Code displays, paired with the session's estimated cost.
- A per-session menu (⋯ button) with "Copy session ID".
- Each session shows the model it currently uses; a "+N" badge reveals the model-switch timeline on hover.
- Each session shows a single estimated cost in whole dollars ("$19", or "<$1" below a dollar), expandable on hover to the full per-tier breakdown. Cost is computed per model and driven by an editable `pricing.json` you maintain by hand.
- A badge shows how many subagents a session is running (and recently finished), with a tooltip listing what each is doing.
- A badge shows the background OS processes a session is running (e.g. a watched build or scan), with the process names in the tooltip.
- The header shows the globally configured default effort level.
- Collapsible project panels; a collapsed panel summarizes its most urgent session status.
- Host application shown per session (VS Code, JetBrains IDEs, terminals, and others), with a CLI marker for terminal-driven sessions.
- Clicking a session brings its hosting window to the foreground; VS Code extension sessions jump tab-exact via the official deep link (requires extension v2.1.72 or newer).
- Live-ticking activity age per session.
- Light and dark theme with a toggle in the header, following the system preference by default.
- Fully local, read-only operation - no network, no credentials, and nothing ever leaves your machine.
- 13 languages, auto-detected from the system locale.
- Optional settings file to tune the poll interval and window size.

[Unreleased]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.13.0...v1.0.0
[0.13.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/jens-duttke/agent-monitor-for-claude/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/jens-duttke/agent-monitor-for-claude/releases/tag/v0.1.0
