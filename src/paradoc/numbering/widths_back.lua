-- Runs right after pandoc-crossref, and puts back the widths that `widths_aside.lua` set aside.

function Image(image)
  local width = image.attributes['paradoc-width']
  if width then
    image.attributes['paradoc-width'] = nil
    image.attributes.width = width
    return image
  end
end
