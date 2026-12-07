-- WaveController Proactive Route Guard (WirePlumber 0.5)
--
-- Runs at the start of WirePlumber's `select-target` hook chain (before
-- `linking/find-defined-target` and `linking/find-default-target`).
--
-- While WaveController is running, it publishes its assigned playback-channel
-- rules into PipeWire's `default` metadata under key `wavecontroller.route_guard`.
-- When a matching application opens a new `Stream/Output/Audio` node:
--   * Exposed virtual-sink channels: routes directly to `WaveController_Channel_<id>`
--     at T+1ms with zero Desktop Audio bleed.
--   * Standard submix-loopback channels (e.g. Spotify, Discord): stops WirePlumber
--     from auto-linking the stream to Desktop Audio / default sink so WaveController's
--     real-time watcher attaches the channel's exact submix loopbacks with 0 ms bleed.
--
-- Fail-safe: If WaveController is not running (metadata cleared or no live
-- WaveController submix/meter nodes exist in the graph), this hook is a strict no-op.

local lutils = require ("linking-utils")
local cutils = require ("common-utils")
local log = Log.open_topic ("s-linking")

local METADATA_KEY = "wavecontroller.route_guard"

local SKIP_ROLES = {
  event = true,
  notification = true,
  phone = true,
  animation = true,
  a11y = true,
}

local GENERIC_NAMES = {
  chromium = true,
  playback = true,
  ["webrtc voiceengine"] = true,
  webrtc_audio_sink = true,
  ["alsa playback"] = true,
  ["pipewire alsa"] = true,
}

local function basename_lower (path)
  if type (path) ~= "string" or path == "" then
    return ""
  end
  local s = path:lower ():match ("^%s*(.-)%s*$")
  local base = s:match ("([^/\\]+)$")
  return base or s
end

local function compact_alnum (s)
  if type (s) ~= "string" then
    return ""
  end
  local cleaned = s:lower ():gsub ("%.exe$", ""):gsub ("%.x86_64$", ""):gsub ("%.x86$", ""):gsub ("%.bin$", ""):gsub ("%.sh$", "")
  return cleaned:gsub ("[^a-z0-9]+", "")
end

local function strip_wrappers (s)
  if type (s) ~= "string" or s == "" then
    return ""
  end
  local low = s:lower ():match ("^%s*(.-)%s*$")
  -- Unwrap "ALSA Playback [Spotify]" / "PipeWire ALSA [Spotify]"
  local inner = low:match ("^pipewire%s+alsa%s*%[(.-)%]$") or low:match ("^alsa%s+playback%s*%[(.-)%]$")
  if inner and inner ~= "" then
    low = inner:match ("^%s*(.-)%s*$")
  end
  -- Strip "alsa_playback." prefix and trailing "[Playback]"
  low = low:gsub ("^alsa_playback%.", "")
  low = low:gsub ("%s*%[playback%]%s*$", "")
  low = low:gsub ("^%s*(.-)%s*$", "%1")
  return low
end

local function token_matches_text (token, text)
  if type (token) ~= "string" or type (text) ~= "string" then
    return false
  end
  local t = token:lower ():match ("^%s*(.-)%s*$")
  local s = text:lower ():match ("^%s*(.-)%s*$")
  if t == "" or s == "" or #t < 3 then
    return false
  end
  if t == s then
    return true
  end

  local t_alnum = compact_alnum (t)
  local s_alnum = compact_alnum (s)
  if #t_alnum >= 4 and #s_alnum >= 4 and t_alnum == s_alnum then
    return true
  end

  -- Strip trailing numeric instance suffix e.g. "spotify-1", "discord-2"
  local s_no_num = s:gsub ("[%-%_%s]+%d+$", "")
  if s_no_num ~= "" and s_no_num == t then
    return true
  end

  -- Exact word-boundary match for multi-word names (e.g. "Music Assistant")
  local norm_s = s:gsub ("[%[%]()]", " "):gsub ("[%s%-_.:/]+", " "):match ("^%s*(.-)%s*$")
  local norm_t = t:gsub ("[%[%]()]", " "):gsub ("[%s%-_.:/]+", " "):match ("^%s*(.-)%s*$")
  if norm_t ~= "" and norm_s == norm_t then
    return true
  end

  return false
end

local function is_wavecontroller_live (om)
  for lnkbl in om:iterate { type = "SiLinkable" } do
    local nn = lnkbl.properties ["node.name"] or ""
    if nn:find ("^input%.WaveController_submix_") or
       nn:find ("^output%.WaveController_submix_") or
       nn:find ("^wave_meter_") or
       nn == "wave_sink_monitor" then
      return true
    end
  end
  return false
end

local function collect_stream_identifiers (source, si_props)
  local ids = {
    binary = {},
    app_id = {},
    name = {},
  }

  local function add_unique (list, val)
    if type (val) ~= "string" or val == "" then
      return
    end
    for _, existing in ipairs (list) do
      if existing == val then
        return
      end
    end
    table.insert (list, val)
  end

  local bin = basename_lower (si_props ["application.process.binary"])
  if bin ~= "" then
    add_unique (ids.binary, bin)
  end

  local app_id = (si_props ["application.id"] or ""):lower ():match ("^%s*(.-)%s*$")
  if app_id ~= "" then
    add_unique (ids.app_id, app_id)
  end
  local portal_id = (si_props ["pipewire.access.portal.app_id"] or ""):lower ():match ("^%s*(.-)%s*$")
  if portal_id ~= "" then
    add_unique (ids.app_id, portal_id)
  end

  -- Also inspect associated PipeWire Client properties (Flatpak/Electron apps
  -- often expose portal app_id and process binary on the Client object).
  local client_id = si_props ["client.id"]
  if client_id then
    local ok_client, client = pcall (function ()
      local clients_om = source:call ("get-object-manager", "client")
      if not clients_om then
        return nil
      end
      return clients_om:lookup {
        Constraint { "bound-id", "=", client_id, type = "gobject" }
      }
    end)
    if ok_client and client and client.properties then
      local cprops = client.properties
      local c_bin = basename_lower (cprops ["application.process.binary"])
      if c_bin ~= "" then
        add_unique (ids.binary, c_bin)
      end
      local c_app_id = (cprops ["application.id"] or ""):lower ():match ("^%s*(.-)%s*$")
      if c_app_id ~= "" then
        add_unique (ids.app_id, c_app_id)
      end
      local c_portal = (cprops ["pipewire.access.portal.app_id"] or ""):lower ():match ("^%s*(.-)%s*$")
      if c_portal ~= "" then
        add_unique (ids.app_id, c_portal)
      end
      local c_app = strip_wrappers (cprops ["application.name"])
      if c_app ~= "" and not GENERIC_NAMES [c_app] then
        add_unique (ids.name, c_app)
      end
    end
  end

  local n_app = strip_wrappers (si_props ["application.name"])
  if n_app ~= "" and not GENERIC_NAMES [n_app] then
    add_unique (ids.name, n_app)
  end

  local n_name = strip_wrappers (si_props ["node.name"])
  if n_name ~= "" and not GENERIC_NAMES [n_name] then
    add_unique (ids.name, n_name)
  end

  return ids
end

local function match_channel (channels, ids)
  if type (channels) ~= "table" then
    return nil
  end
  for _, ch in ipairs (channels) do
    if type (ch) == "table" and type (ch.tokens) == "table" then
      for _, tok in ipairs (ch.tokens) do
        -- 1. Highest confidence: exact binary or Flatpak/portal app_id
        for _, b in ipairs (ids.binary) do
          if token_matches_text (tok, b) then
            return ch
          end
        end
        for _, aid in ipairs (ids.app_id) do
          if token_matches_text (tok, aid) then
            return ch
          end
        end
        -- 2. Application name / node name (excluding generic Chromium/Playback names
        -- and never matching media.name so browser tabs are never mis-routed)
        for _, nm in ipairs (ids.name) do
          if token_matches_text (tok, nm) then
            return ch
          end
        end
      end
    end
  end
  return nil
end

local function get_candidate_targets (matched)
  local targets = {}
  local seen = {}
  local function add_t (name)
    if type (name) == "string" and name ~= "" and not seen [name] then
      seen [name] = true
      table.insert (targets, name)
    end
  end
  if type (matched.target_nodes) == "table" then
    for _, name in ipairs (matched.target_nodes) do
      add_t (name)
    end
  end
  add_t (matched.target_sink)
  return targets
end

local function has_external_link_to_any (source, si_node_id, allowed_node_ids)
  if not si_node_id then
    return false
  end
  local ok_om, links_om = pcall (function ()
    return source:call ("get-object-manager", "link")
  end)
  if not ok_om or not links_om then
    return false
  end
  for l in links_om:iterate () do
    local p = l.properties
    if p then
      local out_id = tonumber (p ["link.output.node"])
      local in_id = tonumber (p ["link.input.node"])
      if out_id == si_node_id and in_id and allowed_node_ids [in_id] then
        return true
      end
    end
  end
  return false
end

SimpleEventHook {
  name = "linking/wavecontroller-route-guard",
  before = "linking/find-defined-target",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "select-target" },
    },
  },
  execute = function (event)
    local source, om, si, si_props, si_flags, target =
        lutils:unwrap_select_target_event (event)

    -- Respect any target already picked by an earlier hook
    if target then
      return
    end

    -- Only guard application playback streams
    if si_props ["media.class"] ~= "Stream/Output/Audio" then
      return
    end

    -- Never intercept WaveController's own loopbacks/meters/FX nodes
    local raw_node_name = si_props ["node.name"] or ""
    if raw_node_name:find ("^WaveController_") or
       raw_node_name:find ("^output%.WaveController_") or
       raw_node_name:find ("^input%.WaveController_") or
       raw_node_name:find ("^wave_") or
       raw_node_name:find ("^output%.wave_") or
       raw_node_name:find ("^input%.wave_") then
      return
    end

    -- Skip system/notification streams and pavucontrol
    local role = (si_props ["media.role"] or ""):lower ()
    if SKIP_ROLES [role] then
      return
    end
    local app_id_low = (si_props ["application.id"] or ""):lower ()
    if app_id_low == "org.pulseaudio.pavucontrol" then
      return
    end

    -- Read live route-guard rules published by WaveController into default metadata
    local metadata = cutils.get_default_metadata_object ()
    if not metadata then
      return
    end

    local raw_cfg = metadata:find (0, METADATA_KEY)
    if not raw_cfg or raw_cfg == "" then
      return
    end

    local ok, cfg = pcall (function ()
      return Json.Raw (raw_cfg):parse ()
    end)
    if not ok or type (cfg) ~= "table" or not cfg.active or type (cfg.channels) ~= "table" then
      return
    end

    -- Crash-safe liveness check: only guard while live WaveController nodes exist
    if not is_wavecontroller_live (om) then
      return
    end

    local ids = collect_stream_identifiers (source, si_props)
    local matched = match_channel (cfg.channels, ids)
    if not matched then
      return
    end

    -- Resolve live WirePlumber linkable targets for this channel (either the
    -- exposed virtual sink `WaveController_Channel_<id>` or active submix
    -- loopback inputs `input.WaveController_submix_<id>_<mix>`).
    -- Handing WirePlumber the real target lets `si-standard-link` negotiate DSP
    -- ports immediately (critical for fresh Stream/Output/Audio adapters that
    -- start with 0 output ports) with zero Desktop Audio bleed.
    local candidate_names = get_candidate_targets (matched)
    local target_dir = cutils.getTargetDirection (si_props)
    local by_name = {}
    for lnkbl in om:iterate { type = "SiLinkable" } do
      local tprops = lnkbl.properties
      local tname = tprops ["node.name"]
      if tname and not by_name [tname] and
         tprops ["item.node.direction"] == target_dir and
         lutils.canLink (si_props, lnkbl) then
        by_name [tname] = lnkbl
      end
    end

    local live_targets = {}
    local live_by_si_id = {}
    local live_by_node_id = {}
    for _, name in ipairs (candidate_names) do
      local lnkbl = by_name [name]
      if lnkbl then
        table.insert (live_targets, lnkbl)
        live_by_si_id [lnkbl.id] = lnkbl
        local t_nid = tonumber (lnkbl.properties ["node.id"])
        if t_nid then
          live_by_node_id [t_nid] = lnkbl
        end
      end
    end

    -- 1. Already linked by WirePlumber to a valid target for this channel: keep
    --    the existing target so prepare-link does zero link churn.
    if si_flags and si_flags.peer_id and live_by_si_id [si_flags.peer_id] then
      event:set_data ("target", live_by_si_id [si_flags.peer_id])
      return
    end

    -- 2. Already linked externally (via WaveController pw-link) to a valid active
    --    submix for this channel (e.g. primary submix was muted while secondary
    --    submix keeps playing): hold without creating a duplicate SiLink/EEXIST.
    local si_node_id = tonumber (si_props ["node.id"])
    if (not si_flags or not si_flags.peer_id) and
       has_external_link_to_any (source, si_node_id, live_by_node_id) then
      log:info (si, string.format (
        "WaveController route guard: keeping existing WaveController link for '%s' (channel '%s')",
        tostring (raw_node_name), tostring (matched.id)))
      event:stop_processing ()
      return
    end

    -- 3. Route directly to the highest-priority live target for this channel at T+0 ms.
    if #live_targets > 0 then
      local chosen = live_targets [1]
      log:info (si, string.format (
        "WaveController route guard: routing '%s' -> '%s' (channel '%s')",
        tostring (raw_node_name), tostring (chosen.properties ["node.name"]), tostring (matched.id)))
      event:set_data ("target", chosen)
      return
    end

    -- 4. Channel has no active unmuted submix right now: sever any stale WirePlumber
    --    link and hold the stream so it cannot bleed into Desktop Audio.
    if si_flags and si_flags.peer_id then
      local stale_link = lutils.lookupLink (si.id, si_flags.peer_id)
      if stale_link ~= nil then
        si_flags.peer_id = nil
        stale_link:remove ()
      end
    end

    log:info (si, string.format (
      "WaveController route guard: holding '%s' for channel '%s' (no active submix; preventing default-sink bleed)",
      tostring (raw_node_name), tostring (matched.id)))
    event:stop_processing ()
  end
}:register ()

SimpleEventHook {
  name = "linking/wavecontroller-route-guard-rescan",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "metadata-changed" },
      Constraint { "metadata.name", "=", "default" },
      Constraint { "event.subject.key", "=", METADATA_KEY },
    },
  },
  execute = function (event)
    local source = event:get_source ()
    source:call ("schedule-rescan", "linking")
  end
}:register ()

log:notice ("WaveController proactive route guard active")
