@stub @smoke @scrapecreators-onboarding
Feature: ScrapeCreators onboarding and global disable lifecycle
  Scenario: Cold-start ScrapeCreators onboarding flows into Project Providers and Playground Fetch inference
    Given the projects backend is stubbed for a system administrator
    And I am a member of project Alpha with role project_admin
    When I visit project Alpha and open Provider keys
    And I onboard a ScrapeCreators vault key labelled "Alpha SC" and share it with project Alpha
    And I return to project Alpha via the Back to project link
    And I open the Providers page of project Alpha
    Then ScrapeCreators appears with its official logo in both Search and Fetch provider orders
    When I open the Playground of project Alpha
    Then ScrapeCreators is selectable in Playground Search and Fetch and pasting an Instagram profile URL selects Profile

  Scenario: Globally disabling a pooled provider keeps it visible across surfaces and preserves custom order
    Given the projects backend is stubbed for a system administrator
    And I am a member of project Alpha with role project_admin
    When I visit project Alpha and open Provider keys
    And I onboard a ScrapeCreators vault key labelled "Alpha SC" and share it with project Alpha
    And I open the Providers page of project Alpha
    And I save a custom Search order with Keenable above ScrapeCreators
    When I toggle ScrapeCreators globally off in Provider catalog and see the canonical toast
    Then project Alpha Providers shows ScrapeCreators disabled by system with admin link and no mid-word wrap
    And Provider keys shows ScrapeCreators disabled by system on key "Alpha SC"
    And project Alpha Playground omits ScrapeCreators from pickers and explains why
    And a non-admin member on project Alpha Providers sees no System Providers link for ScrapeCreators
    When I restore admin access and toggle ScrapeCreators globally on in Provider catalog
    Then project Alpha Providers restores ScrapeCreators in the saved custom Search order
