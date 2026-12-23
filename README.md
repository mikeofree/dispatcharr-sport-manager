# Sport Manager

Dispatcharr plugin that turns sports channels on for game day and off when the game is over. Matches channel names against ESPN's schedule.

Not affiliated with Dispatcharr or ESPN.

<img width="1104" height="904" alt="image" src="https://github.com/user-attachments/assets/f957a08e-d182-4cb0-8a6e-5ebe8154a4a2" />


## Features

- Toggles only the channel switch in the profile you choose
- Preview mode shows changes before anything is written
- Turns channels off once ESPN marks the game final
- Leaves linear channels (such as Red Zone) untouched
- Built-in scheduler, plus a restart script for the host
- NFL, MLB, NCAAF, NBA, NHL, MLS and EPL, with more through advanced mappings

## Quick start

```bash
docker exec dispatcharr mkdir -p /data/plugins/sport_manager
docker cp sport_manager/plugin.py dispatcharr:/data/plugins/sport_manager/
docker cp sport_manager/plugin.json dispatcharr:/data/plugins/sport_manager/
```

1. Reload plugins in Dispatcharr and enable Sport Manager.
2. Enter your **Profile Name** and channel group names, then save.
3. Click **Preview**, check the results, then click **Apply Now**.
4. To run on a schedule, set **Run times**, click **Test Startup**, then **Enable Native Scheduler**.

## After a restart

The scheduler stops when the container restarts. Run this on the Docker host to start it again and apply changes:

```bash
sudo ./sport_manager_post_start.sh
```

Recommended cron entries (`sudo crontab -e`):

```cron
# Start the scheduler after a host reboot
@reboot   /bin/bash /path/to/sport_manager_post_start.sh >/dev/null 2>&1
# Weekly refresh, Saturday at 5:00 AM
0 5 * * 6 /bin/bash /path/to/sport_manager_post_start.sh >/dev/null 2>&1
```

Cron does not detect a container restart on its own, so run the script by hand after one. Do the same after updating the plugin or changing run times. Output is logged to `/var/log/sport_manager_post_start.log`.

## Folder layout

```
├── sport_manager/
│   ├── plugin.py
│   └── plugin.json
└── sport_manager_post_start.sh
```

## Configuration

| Setting | Default | Description |
|---|---|---|
| Profile Name | blank | Required. Nothing changes without it |
| NFL / MLB / NCAAF Channel Group Name | `USA \| NFL`, `USA \| MLB`, `USA \| NCAAF` | Leave blank to skip |
| NBA / NHL / MLS / EPL Channel Group Name | blank | Leave blank to skip |
| Additional mappings | blank | One `Group Name=league` per line: `laliga`, `ncaa-baseball`, `ncaamb`, `ncaawb`, `ufc`, `wnba` |
| Your Timezone | `America/Los_Angeles` | Decides what counts as today |
| Days to look back / ahead | `1` / `3` | Schedule search window |
| Match confidence threshold | `60` | 0 to 100 |
| Turn off when final | on | Uses ESPN's game status |
| Grace period after Final | `0` | Not implemented yet |
| Turn off unmatched channels | off | Only channels named like a matchup |
| Run times | blank | `06:00,13:00` or `every 1h` |

## Notes

- Team names are matched approximately, so check Preview for misses.
- ESPN's public API is unofficial and may change.
- A provider refresh may turn channels back on (not confirmed). Apply again if it does.
