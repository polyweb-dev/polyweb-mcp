@routing
Feature: Project provider order
  Scenario: An admin chooses free providers first for search
    Given an offline project with free and paid search providers
    When the project admin chooses Free first for Search
    Then the Search order lists the free provider first
    When the project admin submits a search
    Then the search uses the free provider

  Scenario: Globally disabled ScrapeCreators stays in project order while blocking execution
    Given an offline project with ScrapeCreators and Exa pools
    Then ScrapeCreators defaults to globally enabled and appears in project order as "ScrapeCreators"
    When the project admin saves custom Search order "scrapecreators,exa"
    And the system admin globally disables "scrapecreators"
    Then the project Search order still includes "scrapecreators" in custom order "scrapecreators,exa"
    When the project admin saves custom Search order "exa,scrapecreators"
    Then requiring "scrapecreators" for Search returns 503 with zero ScrapeCreators upstream calls
    When the system admin globally enables "scrapecreators"
    Then the project Search order still preserves custom order "exa,scrapecreators"
