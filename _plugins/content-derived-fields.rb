module Jekyll
  module ContentDerivedFields
    # Constants for the Expected Timespent Model
    # y: expected time
    # x: total time
    # s: horizontal asymptote (max expected time)
    # m: vertical asymptote (inv growth rate)
    # c: x-axis intercept
    # f = c/m
    # Full equation is:
    #   y = s[f+(x*(1-f)/(x-m))]
    # Values were chosen by a combination of intuition
    # and validation against video watch data in GA4
    # Numbers are therefore highly approximate
    # KEEP THESE VALUES IN SYNC WITH website.py
    @@etm = {
        max_expected_mins: 60.0,
        max_expected_mins_featured: 90.0,
        x_inter: -0.2,
        y_asymt: -165.0
    }
    @@etm[:offset] = @@etm[:x_inter] / @@etm[:y_asymt]
    def self.expected_mins(item)
        mins = item.data['total_mins'].to_f
        if mins == 0
            return nil
        end
        if !(item.data['free']) and item.data['excerpt_url']
            mins *= 0.15 # expect excerpts to contain 15% of the original
        end
        ratio = (1.0 - @@etm[:offset]) / (mins - @@etm[:y_asymt])
        ratio *= mins
        ratio += @@etm[:offset]
        if item.data['status'].to_s == 'featured'
            ret = @@etm[:max_expected_mins_featured] * ratio
        else
            ret = @@etm[:max_expected_mins] * ratio
        end
        # make adjustments based on relative conversion likelihood for harder-to-access items
        if !(item.data['drive_links']) and item.data['subcat'].to_s == 'podcast'
            ret *= 0.5
        end
        if !(item.data['free']) and !(item.data['excerpt_url'])
            ret *= 0.01
        end
        return ret
    end

    def self.get_featured_post_for_item(item)
        slug = item.data['slug'].to_s
        for p in item.site.posts.docs
          if p.content.include?(slug)
            return p
          end
        end
        return nil
    end

    def self.base_stars_for_item(item)
        if item.data['status'].to_s == 'rejected'
          return 1
        end
        if not item.data['course']
          return 2
        end
        if item.data['status'].to_s != 'featured'
          return 3
        end
        return 4
     end

    def self.derive_fields(item)
        # content_path
        item.data['content_path'] = item.relative_path[9...-3]

        # stars and featuring post
        item.data['stars'] = base_stars_for_item(item)
        item.data['featured_post'] = nil
        item.data['free'] = !!(item.data['external_url'] or item.data['file_links'] or item.data['drive_links'])
        if item.data['stars'].to_i == 4 and item.data['free']
            item.data['featured_post'] = get_featured_post_for_item(item)
            if item.data['featured_post']
                item.data['stars'] = 5
            end
        end

        # page_count (won't be set if no "pages" field present)
        item.data['page_count'] = item.data['pages'].to_i if item.data['pages']
        if item.data['pages'].to_s.include?('--')
          a, b = item.data['pages'].to_s.split('--').map(&:to_i)
          item.data['page_count'] = b - a + 1
        end
        item.data['total_mins'] = item.data['minutes'].to_f
        if item.data['page_count'] and !(item.data['minutes'])
            item.data['total_mins'] = item.data['page_count'].to_f * item.site.data['content']['mins_per_page']
            if item.data['category'] == 'canon'
                item.data['total_mins'] *= 2.5 # Assume canonical works require deeper reading
            elsif item.data['category'] == 'reference'
                item.data['total_mins'] *= 0.1 # Assume reference works will only be partially read
            end
        end
        item.data['course_mins'] = (item.data['total_mins'] * item.data['course_time_multiplier']).round()

        # set the expected value of downloading this item
        # note this relies on many of the previously computed field values!
        item.data['expected_mins'] = expected_mins(item)
        if item.data['expected_mins']
            stars = item.data['stars'].to_f
            if item.data['category'].to_s == 'canon'
                stars += 1.0
            end
            # 2.5 cents per star per minute. Make sure to keep this value in sync with
            # _include/inline-av-player.html which logs av watch time at the same value
            item.data['expected_value'] = 0.025 * stars * item.data['expected_mins'].to_f
        else
            # use old algo as a fallback in case of no pages/minutes value
            item.data['expected_value'] = item.data['base_value'].to_f
            if item.data['status'].to_s == 'featured'
                item.data['expected_value'] *= 2.0
            end
        end
        item.data['expected_value'] = item.data['expected_value'].to_f.round(3)
    end

    # A title such as "Compassionate Violence?: On the Ethical Implications of
    # Tantric Buddhist Ritual" keeps the colon in the front matter, because the
    # colon is what separates the subtitle. On the site, though, the "?:" should
    # read as "?". So the title becomes "Compassionate Violence? On the…" for
    # every page, list, feed and citation, and the original is kept in
    # raw_title for the layouts that split off the subtitle.
    def self.drop_colon_after_question(item)
        raw_title = item.data['title'].to_s
        return unless raw_title.match?(/[?!]: /)
        item.data['raw_title'] = raw_title
        item.data['title'] = raw_title.gsub(/([?!]): /, '\1 ')
    end

    # Everything is set right after the site is read, before anything renders,
    # because pages that render before an item still show its values: author
    # pages (the authors collection comes first) and the similar content lists
    # on other content pages.
    Jekyll::Hooks.register :site, :post_read do |site|
        site.collections['content'].docs.each do |item|
            derive_fields(item)
            drop_colon_after_question(item)
        end
    end
  end
end

