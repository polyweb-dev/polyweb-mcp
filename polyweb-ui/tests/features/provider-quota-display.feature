@stub @quota
Feature: Provider quota display stays honest
  The Key balances table shows each balance as an exact figure with no
  allowance cards and no bars.
  Unknown fields stay hidden and invented balances never appear.
  Manual entry keeps its action-only controls. Parallel OAuth is managed in
  Keys and pools, which the Quotas page links to.

  Background:
    Given I navigate to the web application

  @stub @quota @brave
  Scenario: Brave finite credits render exact funds with no bar
    Given the stubbed provider limits show "Brave finite credits"
    And the stubbed credit totals show "Brave no use"
    And the Brave key "Brave work" reports "1234.5" USD remaining
    When I navigate directly to "/system/quotas"
    Then I should see the "Quotas" heading
    And the Brave balance should show "$4.50 / $5.00"
    And the Brave row should show no bar or percent
    And the Brave balance hover text should contain "Reported by provider"
    And the Brave key balance shows "Brave work" and "$1,234.50 left"
    And the usage view should not show "USD left"
    And the usage view should not show "∞"
    And the usage view should not show "n/a"

  @stub @quota @parallel
  Scenario: Parallel without limits keeps no row and no invented balance
    Given the stubbed provider limits show "Brave finite credits"
    And the stubbed credit totals show "Brave no use"
    When I navigate directly to "/system/quotas"
    Then I should see the "Quotas" heading
    And the usage view should show "Key balances"
    And the usage view should not show "Allowance left"
    And the usage view should not show "Parallel"
    And the usage view should not show "∞"
    And the usage view should not show "Tier split unavailable"

  @stub @quota @manual
  Scenario: Brave manual entry opens a USD balance dialog from the row
    Given the stubbed provider limits show "Brave finite credits"
    And the stubbed credit totals show "Brave no use"
    When I navigate directly to "/system/quotas"
    And I open the credit manual entry for "brave"
    Then the manual entry should show "Balance type"
    And the manual entry should show "Allowance (USD)"
    And the manual entry should show "Balance remaining (USD)"
    When I cancel the credit dialog
    Then the usage view should show "Brave"

  @stub @quota @oauth
  Scenario: Quotas directs Parallel pairing to Keys and pools
    Given the stubbed provider limits show "Brave finite credits plus Parallel card"
    And the stubbed credit totals show "Brave no use"
    When I navigate directly to "/system/quotas"
    Then I should see the "Quotas" heading
    And the usage view should show "Parallel"
    And the usage view offers no OAuth pairing control
    And Quotas links to Keys and pools for Parallel
    And the usage view should not show "∞"

  @stub @quota @keenable
  Scenario: Unknown credits render no invented figure or funds
    Given the stubbed provider limits show "Brave unknown credits"
    And the stubbed credit totals show "Brave no use"
    When I navigate directly to "/system/quotas"
    Then I should see the "Quotas" heading
    And the Brave row should show no bar or percent
    And the usage view should not show "Unknown"
    And the usage view should not show "n/a"
    And the usage view should not show "∞"

  @stub @quota @tavily
  Scenario: Tavily native Credits render with Credits labels
    Given the stubbed provider limits show "Tavily finite credits"
    And the stubbed credit totals show "Tavily search and extract use"
    When I navigate directly to "/system/quotas"
    Then I should see the "Quotas" heading
    And the Tavily balance should show "1,000 / 1,000 credits"
    And the Tavily row should show no bar or percent
    And the usage view should show "Usage totals"
    And the usage view should show "URLs fetched"
    And the usage view should show "$0.0096"
    Given the stubbed session works in project Alpha
    And project Alpha has a "tavily" pool for search
    When I open the "playground" section of project Alpha
    And I pin the playground provider to "Tavily"
    And I submit the playground search query "stubbed query"
    Then the search telemetry should show "Cost"
    And the search telemetry should show "$0.0080"

  @stub @quota @tavily
  Scenario: Tavily out-of-Credits 402 reaches the user at once
    Given the stubbed provider limits show "Tavily finite credits"
    And the stubbed credit totals show "Tavily no use"
    And the stubbed session works in project Alpha
    And project Alpha has a "tavily" pool for search
    When I open the "playground" section of project Alpha
    And I pin the playground provider to "Tavily"
    And I submit the playground search query "tavily out of credits probe"
    Then the playground search error should show "Tavily is out of Credits. Wait until reset or upgrade."
