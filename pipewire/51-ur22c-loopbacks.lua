-- WirePlumber dynamic loopback manager for Steinberg UR22C (USB Configuration 2).
--
-- Automatically creates the virtual audio endpoints (Music, Voice, DAW, Streaming,
-- Voice In, and Inputs) only when the UR22C multichannel ALSA device is connected,
-- and unloads them immediately when the hardware is disconnected.

local playback_modules = {}
local capture_modules = {}
local playback_node_id = nil
local capture_node_id = nil

local function create_loopback(capture_props, playback_props)
  local args = Json.Object {
    ["capture.props"] = Json.Object(capture_props),
    ["playback.props"] = Json.Object(playback_props),
  }
  return LocalModule("libpipewire-module-loopback", args:get_data(), {})
end

local function get_input_mode()
  local s = Conf.get_section_as_json("ur22c.inputs")
  if s then
    local data = s:parse()
    if data and data.mode == "mono" then
      return "mono"
    end
  end
  return "stereo"
end

local function teardown_playback()
  for _, m in ipairs(playback_modules) do
    pcall(function() m:unload() end)
  end
  playback_modules = {}
  playback_node_id = nil
  collectgarbage()
end

local function setup_playback(node)
  if #playback_modules > 0 then
    return
  end
  playback_node_id = node.id
  local node_name = node.properties["node.name"]

  -- UR22C Music: playback ch0/ch1 (AUX0/AUX1)
  table.insert(playback_modules, create_loopback({
    ["node.name"] = "ur22c-music",
    ["node.description"] = "UR22C Music",
    ["media.class"] = "Audio/Sink",
    ["audio.position"] = "[ FL FR ]",
  }, {
    ["node.name"] = "ur22c-music-playback",
    ["target.object"] = node_name,
    ["audio.position"] = "[ AUX0 AUX1 ]",
    ["media.class"] = "Stream/Output/Audio/Internal",
    ["stream.dont-remix"] = true,
    ["node.passive"] = true,
    ["node.dont-reconnect"] = false,
  }))

  -- UR22C Voice: playback ch2/ch3 (AUX2/AUX3)
  table.insert(playback_modules, create_loopback({
    ["node.name"] = "ur22c-voice",
    ["node.description"] = "UR22C Voice",
    ["media.class"] = "Audio/Sink",
    ["audio.position"] = "[ FL FR ]",
  }, {
    ["node.name"] = "ur22c-voice-playback",
    ["target.object"] = node_name,
    ["audio.position"] = "[ AUX2 AUX3 ]",
    ["media.class"] = "Stream/Output/Audio/Internal",
    ["stream.dont-remix"] = true,
    ["node.passive"] = true,
    ["node.dont-reconnect"] = false,
  }))

  -- UR22C DAW: playback ch4/ch5 (AUX4/AUX5)
  table.insert(playback_modules, create_loopback({
    ["node.name"] = "ur22c-daw",
    ["node.description"] = "UR22C DAW",
    ["media.class"] = "Audio/Sink",
    ["audio.position"] = "[ FL FR ]",
  }, {
    ["node.name"] = "ur22c-daw-playback",
    ["target.object"] = node_name,
    ["audio.position"] = "[ AUX4 AUX5 ]",
    ["media.class"] = "Stream/Output/Audio/Internal",
    ["stream.dont-remix"] = true,
    ["node.passive"] = true,
    ["node.dont-reconnect"] = false,
  }))
end

local function teardown_capture()
  for _, m in ipairs(capture_modules) do
    pcall(function() m:unload() end)
  end
  capture_modules = {}
  capture_node_id = nil
  collectgarbage()
end

local function setup_capture(node)
  if #capture_modules > 0 then
    return
  end
  capture_node_id = node.id
  local node_name = node.properties["node.name"]

  -- UR22C Streaming: capture ch2/ch3 (AUX2/AUX3, full loopback mix)
  table.insert(capture_modules, create_loopback({
    ["node.name"] = "ur22c-streaming-capture",
    ["target.object"] = node_name,
    ["audio.position"] = "[ AUX2 AUX3 ]",
    ["media.class"] = "Stream/Input/Audio/Internal",
    ["stream.dont-remix"] = true,
    ["node.passive"] = true,
    ["node.dont-reconnect"] = false,
  }, {
    ["node.name"] = "ur22c-streaming",
    ["node.description"] = "UR22C Streaming",
    ["media.class"] = "Audio/Source",
    ["audio.position"] = "[ FL FR ]",
  }))

  -- UR22C Voice In: capture ch4/ch5 (AUX4/AUX5, microphone/line inputs)
  table.insert(capture_modules, create_loopback({
    ["node.name"] = "ur22c-voice-in-capture",
    ["target.object"] = node_name,
    ["audio.position"] = "[ AUX4 AUX5 ]",
    ["media.class"] = "Stream/Input/Audio/Internal",
    ["stream.dont-remix"] = true,
    ["node.passive"] = true,
    ["node.dont-reconnect"] = false,
  }, {
    ["node.name"] = "ur22c-voice-in",
    ["node.description"] = "UR22C Voice",
    ["media.class"] = "Audio/Source",
    ["audio.position"] = "[ FL FR ]",
  }))

  -- Input 1 & 2 jacks: capture ch6/ch7 (AUX6/AUX7)
  local mode = get_input_mode()
  if mode == "mono" then
    -- Input 1 (AUX6, mono source)
    table.insert(capture_modules, create_loopback({
      ["node.name"] = "ur22c-input1-capture",
      ["target.object"] = node_name,
      ["audio.position"] = "[ AUX6 ]",
      ["media.class"] = "Stream/Input/Audio/Internal",
      ["stream.dont-remix"] = true,
      ["node.passive"] = true,
      ["node.dont-reconnect"] = false,
    }, {
      ["node.name"] = "ur22c-input1",
      ["node.description"] = "UR22C Input 1",
      ["media.class"] = "Audio/Source",
      ["audio.position"] = "[ MONO ]",
    }))

    -- Input 2 (AUX7, mono source)
    table.insert(capture_modules, create_loopback({
      ["node.name"] = "ur22c-input2-capture",
      ["target.object"] = node_name,
      ["audio.position"] = "[ AUX7 ]",
      ["media.class"] = "Stream/Input/Audio/Internal",
      ["stream.dont-remix"] = true,
      ["node.passive"] = true,
      ["node.dont-reconnect"] = false,
    }, {
      ["node.name"] = "ur22c-input2",
      ["node.description"] = "UR22C Input 2",
      ["media.class"] = "Audio/Source",
      ["audio.position"] = "[ MONO ]",
    }))
  else
    -- Stereo (AUX6/AUX7, stereo source)
    table.insert(capture_modules, create_loopback({
      ["node.name"] = "ur22c-inputs-capture",
      ["target.object"] = node_name,
      ["audio.position"] = "[ AUX6 AUX7 ]",
      ["media.class"] = "Stream/Input/Audio/Internal",
      ["stream.dont-remix"] = true,
      ["node.passive"] = true,
      ["node.dont-reconnect"] = false,
    }, {
      ["node.name"] = "ur22c-inputs",
      ["node.description"] = "UR22C Input 1/2",
      ["media.class"] = "Audio/Source",
      ["audio.position"] = "[ FL FR ]",
    }))
  end
end

local function is_ur22c_raw_playback(node)
  local p = node and node.properties or {}
  local name = p["node.name"] or ""
  return name:find("^alsa_output%.") ~= nil
     and name:find("UR22C") ~= nil
     and name:find("%.playback%.") ~= nil
     and tostring(p["audio.channels"]) == "6"
end

local function is_ur22c_raw_capture(node)
  local p = node and node.properties or {}
  local name = p["node.name"] or ""
  return name:find("^alsa_input%.") ~= nil
     and name:find("UR22C") ~= nil
     and name:find("%.capture%.") ~= nil
     and tostring(p["audio.channels"]) == "8"
end

-- Hook dynamic addition
SimpleEventHook {
  name = "ur22c/node-added",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "node-added" },
      Constraint { "media.class", "#", "Audio/*", type = "pw-global" },
      Constraint { "node.name", "#", "*UR22C*", type = "pw-global" },
    },
  },
  execute = function (event)
    local node = event:get_subject ()
    if not node or not node.properties then return end
    if is_ur22c_raw_playback(node) then
      setup_playback(node)
    elseif is_ur22c_raw_capture(node) then
      setup_capture(node)
    end
  end
}:register ()

-- Hook dynamic removal
SimpleEventHook {
  name = "ur22c/node-removed",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "node-removed" },
    },
  },
  execute = function (event)
    local node = event:get_subject ()
    if not node or not node.id then return end
    if node.id == playback_node_id then
      teardown_playback()
    elseif node.id == capture_node_id then
      teardown_capture()
    end
  end
}:register ()

-- Check if device is already present at startup
local init_om = ObjectManager {
  Interest {
    type = "node",
    Constraint { "media.class", "#", "Audio/*", type = "pw-global" },
    Constraint { "node.name", "#", "*UR22C*", type = "pw-global" },
  }
}

init_om:connect("installed", function()
  for node in init_om:iterate() do
    if is_ur22c_raw_playback(node) then
      setup_playback(node)
    elseif is_ur22c_raw_capture(node) then
      setup_capture(node)
    end
  end
end)

init_om:activate()
