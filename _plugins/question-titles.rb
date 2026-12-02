module Jekyll
  # A title such as "Compassionate Violence?: On the Ethical Implications of
  # Tantric Buddhist Ritual" keeps the colon in the front matter, because the
  # colon is what separates the subtitle. On the site, though, the "?:" should
  # read as "?". So the title becomes "Compassionate Violence? On the…" for
  # every page, list, feed and citation, and the original is kept in
  # split_title for the layouts that split off the subtitle.
  Jekyll::Hooks.register :site, :post_read do |site|
    site.collections['content'].docs.each do |doc|
      title = doc.data['title'].to_s
      next unless title.match?(/[?!]: /)
      doc.data['split_title'] = title
      doc.data['title'] = title.gsub(/([?!]): /, '\1 ')
    end
  end
end
