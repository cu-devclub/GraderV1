package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"

	"github.com/gin-contrib/sessions"
	"github.com/gin-contrib/sessions/cookie"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/joho/godotenv"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"golang.org/x/oauth2"
	"golang.org/x/oauth2/google"
)

var googleOauthConfig *oauth2.Config

func init() {
	if err := godotenv.Load(); err != nil {
        log.Println("No .env file found, reading from container environment")
    }

	file, err := os.Open("client_secrets.json")
	if err != nil {
		log.Fatalf("Unable to open credentials file: %v", err)
	}
	defer file.Close()

	config := struct {
		Web struct {
			ClientID     string   `json:"client_id"`
			ClientSecret string   `json:"client_secret"`
			RedirectURIs []string `json:"redirect_uris"`
		} `json:"web"`
	}{}

	if err := json.NewDecoder(file).Decode(&config); err != nil {
		log.Fatalf("Unable to parse credentials file: %v", err)
	}

	googleOauthConfig = &oauth2.Config{
		ClientID:     config.Web.ClientID,
		ClientSecret: config.Web.ClientSecret,
		RedirectURL:  config.Web.RedirectURIs[0],
		Scopes:       []string{"openid", "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/userinfo.profile"},
		Endpoint:     google.Endpoint,
	}
}

func main() {
	r := gin.Default()
	initTracing(r)

	store := cookie.NewStore([]byte(os.Getenv("COOKIE_SECRET")))
	r.Use(sessions.Sessions("mysession", store))

	// r.GET("/", handleMain)
	r.GET("/login", handleGoogleLogin)
	r.GET("/callback", handleGoogleCallback)

	go serveMetrics()

	r.Run(":5050")
}

// serveMetrics listens on an internal-only port, so /metrics is not reachable through the proxy.
func serveMetrics() {
	mux := http.NewServeMux()
	mux.Handle("/metrics", promhttp.Handler())
	if err := http.ListenAndServe(":2112", mux); err != nil {
		log.Println("Metrics server stopped:", err)
	}
}

func handleGoogleLogin(c *gin.Context) {
	state := uuid.New().String()
	session := sessions.Default(c)
	session.Set("state", state)
	session.Save()

	url := googleOauthConfig.AuthCodeURL(state, oauth2.SetAuthURLParam("prompt", "select_account"))
	c.Redirect(http.StatusTemporaryRedirect, url)
}

func handleGoogleCallback(c *gin.Context) {
	session := sessions.Default(c)
	retrievedState := session.Get("state")

	state := c.Query("state")
	if state != retrievedState {
		log.Println("Invalid OAuth state")
		c.Redirect(http.StatusTemporaryRedirect, "/")
		return
	}

	code := c.Query("code")
	token, err := googleOauthConfig.Exchange(context.Background(), code)
	if err != nil {
		log.Println("Code exchange failed:", err)
		c.Redirect(http.StatusTemporaryRedirect, "/")
		return
	}

	// Google-signed OIDC token; the backend verifies signature, audience and expiry
	rawIDToken, ok := token.Extra("id_token").(string)
	if !ok || rawIDToken == "" {
		log.Println("No id_token in token response")
		c.Redirect(http.StatusTemporaryRedirect, "/")
		return
	}

	frontendCallback := os.Getenv("FRONTEND_CALLBACK_URL")
	if frontendCallback == "" {
		frontendCallback = "https://grader.sc.chula.ac.th/callback"
	}
	c.Redirect(http.StatusTemporaryRedirect, fmt.Sprintf("%s?credential=%s", frontendCallback, rawIDToken))
}
