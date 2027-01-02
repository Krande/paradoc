-- Runs right before pandoc-crossref, which stops at most pictures in a group of subfigures whose width is not a
-- percentage, and drops that width from the others for LaTeX. `widths_back.lua` puts the width back.

local function set_aside(image)
  local width = image.attributes.width
  if width and not width:match('^%d+%%$') and not width:match('^%d+%.%d+%%$') then
    image.attributes['paradoc-width'] = width
    image.attributes.width = nil
    return image
  end
end

function Div(div)
  if div.identifier:match('^fig:') then return div:walk({ Image = set_aside }) end
end
