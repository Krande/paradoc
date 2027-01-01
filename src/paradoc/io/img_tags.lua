-- Makes an image of each <img> tag that `img_tags.py` marked in the markdown. Most writers drop raw HTML.

local UNITS = { px = true, cm = true, mm = true, ['in'] = true, pt = true, pc = true, em = true, ['%'] = true }

-- The last value a style gives the property, as in a browser.
local function in_style(style, property)
  local value
  for name, text in style:lower():gmatch('([%w-]+)%s*:%s*([^;]+)') do
    if name == property then value = text:gsub('!%s*important', ''):gsub('%s+$', '') end
  end
  return value
end

-- Whether the HTML export finds the file of the tag as it is written: src in lower case and in quotes.
local function is_plain(tag)
  return tag:gsub('"[^"]*"', '""'):gsub("'[^']*'", "''"):find('%ssrc=["\']') ~= nil
end

function RawInline(raw)
  if raw.format ~= 'html' or raw.text:sub(1, 4) ~= '<imG' then return nil end
  local tag = '<img' .. raw.text:sub(5)
  local html = FORMAT:match('^html') ~= nil
  if html and is_plain(tag) then return pandoc.RawInline('html', tag) end

  local image
  pandoc.read(tag, 'html'):walk({ Image = function(found) image = found end })
  if not image or html then return image end

  for _, property in ipairs({ 'width', 'height' }) do
    local value = in_style(image.attributes.style or '', property)
    if value == 'auto' then
      image.attributes[property] = nil
    elseif value and UNITS[value:match('^%d*%.?%d+(%D+)$')] then
      image.attributes[property] = value
    end
  end
  return image
end
