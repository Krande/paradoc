-- Runs right before pandoc-crossref, which stops at a picture in a group of subfigures whose width is not a
-- percentage, if the picture shares its paragraph. `widths_back.lua` puts the width back.

local function set_aside(paragraph)
  if #paragraph.content < 2 then return nil end
  for _, item in ipairs(paragraph.content) do
    local width = item.t == 'Image' and item.attributes.width
    if width and not width:match('^%d+%%$') and not width:match('^%d+%.%d+%%$') then
      item.attributes['paradoc-width'] = width
      item.attributes.width = nil
    end
  end
  return paragraph
end

function Div(div)
  if div.identifier:match('^fig:') then return div:walk({ Para = set_aside }) end
end
