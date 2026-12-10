"""Fixed, read-only eBay GraphQL operations and query documents."""

from __future__ import annotations

from enum import StrEnum

_LISTING_V2_FIELDS = """
listingId
marketplace
relistParentListingId
sellerProduct {
  title
  ebayGeneratedTitle
  images {
    ebayImageUrl
    externalImageUrl
    order
  }
}
unansweredQuestions {
  count
}
listingTerms {
  listingFormat
  totalQuantityAvailable
  lifecycleTerms {
    listingStatus
    actualEndAt
    scheduledEndAt
    startAt
    endListingReason
  }
}
items {
  itemId
  itemIdRestReference
  sku
  itemTerms {
    availability {
      quantityAvailable
      quantitySold
    }
    pricingTerms {
      fixedPrice {
        original { value currency }
        converted { value currency }
      }
      auctionPrice {
        startingBidPrice {
          original { value currency }
          converted { value currency }
        }
      }
    }
  }
  auctionDataSummary {
    endAtOrAfter
    biddingEndedAt
    leadingBid {
      bidAmount {
        original { value currency }
        converted { value currency }
      }
    }
    bidStatistics {
      userSubmittedBidCount
    }
  }
  itemOfferOverview {
    negotiationCount
  }
}
"""


class ListingQuery(StrEnum):
    """Allowlisted, read-only eBay GraphQL operations."""

    ACTIVE = "ActiveListings"
    ENDED = "EndedListings"
    DETAILS = "ListingDetails"
    ACTIVE_TELEMETRY = "ActiveListingsTelemetry"
    ENDED_TELEMETRY = "EndedListingsTelemetry"
    USER_WATCH_LIST = "UserWatchList"
    USER_BIDDING_ACTIVITY = "UserBiddingActivity"
    SELLER_NEGOTIATION_HISTORY = "SellerNegotiationHistory"
    CURRENT_USER = "CurrentUser"
    SELLER_ORDERS = "SellerOrders"
    SELLER_COMMITMENTS = "SellerCommitments"


GraphQLOperation = ListingQuery


_QUERIES: dict[ListingQuery, str] = {
    ListingQuery.ACTIVE: """
query ActiveListings($input: SellerActiveListingSearchInput) {
  sellerListingSearch {
    activeListings(searchInput: $input) {
      __typename
      ... on SellerListings {
        listings { listingId }
        pagination { nextCursor totalElements totalPages }
      }
    }
  }
}
""",
    ListingQuery.ENDED: """
query EndedListings($input: SellerEndedListingSearchInput) {
  sellerListingSearch {
    endedListings(searchInput: $input) {
      __typename
      ... on SellerListings {
        listings { listingId }
        pagination { nextCursor totalElements totalPages }
      }
    }
  }
}
""",
    ListingQuery.DETAILS: f"""
query ListingDetails($input: SellerListingsInput!) {{
  sellerListings(input: $input) {{
    __typename
    ... on ListingsSuccess {{
      listings {{
        __typename
        ... on ListingSuccess {{
          listingId
          listing {{
{_LISTING_V2_FIELDS}
          }}
        }}
        ... on ListingPartialSuccess {{
          listingId
          listing {{
{_LISTING_V2_FIELDS}
          }}
          errors {{ errorCode errorMessage }}
        }}
      }}
    }}
    ... on ListingIdsMaxLimitError {{
      errorCode
      errorMessage
      maxAllowed
    }}
  }}
}}
""",
    ListingQuery.ACTIVE_TELEMETRY: f"""
query ActiveListingsTelemetry($input: SellerActiveListingSearchInput) {{
  sellerListingSearch {{
    activeListings(searchInput: $input) {{
      __typename
      ... on SellerListings {{
        listings {{
          listingId
          listing {{
{_LISTING_V2_FIELDS}
          }}
        }}
        pagination {{ nextCursor totalElements totalPages }}
      }}
      ... on SellerListingSearchInvalidInput {{
        errorCode
        errorMessage
      }}
    }}
  }}
}}
""",
    ListingQuery.ENDED_TELEMETRY: """
query EndedListingsTelemetry($input: SellerEndedListingSearchInput) {
  sellerListingSearch {
    endedListings(searchInput: $input) {
      __typename
      ... on SellerListings {
        listings {
          listingId
          listing {
            listingId
            listingTerms {
              totalQuantityAvailable
              lifecycleTerms {
                listingStatus
                actualEndAt
                endListingReason
              }
            }
            items {
              itemId
              itemTerms {
                availability {
                  quantityAvailable
                  quantitySold
                }
              }
            }
          }
        }
        pagination { nextCursor totalElements totalPages }
      }
      ... on SellerListingSearchInvalidInput {
        errorCode
        errorMessage
      }
    }
  }
}
""",
    ListingQuery.USER_WATCH_LIST: """
query UserWatchList($input: UserWatchListInput) {
  userWatchList(input: $input) {
    items {
      startedWatchingAt
      startedWatchingPrice {
        original { value currency }
        converted { value currency }
      }
      item {
        itemId
        itemIdRestReference
        itemTerms {
          availability {
            quantityAvailable
            quantitySold
          }
          pricingTerms {
            fixedPrice {
              original { value currency }
              converted { value currency }
            }
            auctionPrice {
              startingBidPrice {
                original { value currency }
                converted { value currency }
              }
            }
          }
        }
        auctionDataSummary {
          endAtOrAfter
          biddingEndedAt
          leadingBid {
            bidAmount {
              original { value currency }
              converted { value currency }
            }
          }
          bidStatistics {
            userSubmittedBidCount
          }
        }
      }
    }
    pagination {
      nextCursor
      previousCursor
    }
    watchListCount
    watchListMaximum
  }
}
""",
    ListingQuery.USER_BIDDING_ACTIVITY: """
query UserBiddingActivity($input: UserBiddingActivityInput!) {
  userBiddingActivity(input: $input) {
    auctions {
      itemId
      itemIdRestReference
      itemTerms {
        pricingTerms {
          auctionPrice {
            startingBidPrice {
              original { value currency }
              converted { value currency }
            }
          }
        }
      }
      auctionDataSummary {
        itemId
        endAtOrAfter
        biddingEndedAt
        leadingBid {
          bidAmount {
            original { value currency }
            converted { value currency }
          }
        }
        bidStatistics {
          userSubmittedBidCount
        }
        bidderAuctionDetails {
          maxBid {
            original { value currency }
            converted { value currency }
          }
          userBiddingStatus
        }
      }
    }
    paginationOutput {
      nextCursor
      previousCursor
    }
  }
}
""",
    ListingQuery.SELLER_NEGOTIATION_HISTORY: """
query SellerNegotiationHistory($input: SellerNegotiationHistoryInput!) {
  sellerNegotiationHistory(input: $input) {
    __typename
    ... on SellerNegotiationHistorySuccess {
      itemNegotiations {
        item {
          itemId
          itemIdRestReference
        }
        negotiations {
          negotiationId
          latestOffer {
            offerId
            status
            offerCreatorRole
            quantity
            createdAt
            updatedAt
            expiresAt
          }
        }
      }
      pagination {
        nextCursor
        previousCursor
      }
    }
  }
}
""",
    ListingQuery.CURRENT_USER: """
query CurrentUser {
  user {
    userId
    username
    registrationMarketPlace
    userIdChanged
  }
}
""",
    ListingQuery.SELLER_ORDERS: """
query SellerOrders($input: OrdersInput!) {
  orders {
    sellerOrders(input: $input) {
      orders {
        orderId
        orderState {
          __typename
          ... on OrderConfirmed {
            fundingState { __typename }
            cancelState { __typename }
            fulfillmentState { __typename }
          }
        }
        confirmedAt
        placedAt
        updatedAt
        orderLineItems {
          orderLineItemId
          lineItem {
            __typename
            ... on ContractListingItem {
              quantity
              item {
                itemId
                itemIdRestReference
              }
            }
          }
        }
      }
      pagination {
        nextCursor
        previousCursor
      }
    }
  }
}
""",
    ListingQuery.SELLER_COMMITMENTS: """
query SellerCommitments($input: ItemCommitmentsInput!) {
  itemCommitments {
    sellerItemCommitments(input: $input) {
      itemCommitments {
        itemCommitmentId
        state {
          __typename
          ... on ItemCommitmentActive {
            fundingState { __typename }
            cancelState { __typename }
            fulfillmentState { __typename }
          }
        }
        createdAt
        lineItem {
          quantity
          item {
            itemId
            itemIdRestReference
          }
        }
      }
      pagination {
        nextCursor
        previousCursor
      }
    }
  }
}
""",
}
