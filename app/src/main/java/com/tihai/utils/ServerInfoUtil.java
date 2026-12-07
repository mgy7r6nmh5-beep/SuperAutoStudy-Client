package com.tihai.utils;

import com.alibaba.nacos.api.exception.NacosException;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.web.servlet.context.ServletWebServerApplicationContext;
import org.springframework.context.ApplicationContext;
import org.springframework.stereotype.Component;

import java.net.InetAddress;

/**
 * @Copyright : DuanInnovator
 * @Description : 获取服务信息
 * @Author : DuanInnovator
 * @CreateTime : 2025/4/26
 * @Link : <a href="https://github.com/DuanInnovator/TiHaiWuYou-Admin/tree/mine-admin">...</a>
 **/
@Component
@SuppressWarnings("all")
public class ServerInfoUtil {

    @Autowired
    private ApplicationContext applicationContext;

    /**
     * 获取当前服务信息。单机版不需要注册中心，直接返回本机地址。
     * 保留 throws 声明是为了兼容调用方（它们把 NacosException 当通用异常用）。
     * @return ip:port
     */
    public String getCurrentServerInstance() throws NacosException {
        return this.getServerAddress();
    }

    /**
     * 获取服务器IP
     */
    private String getServerIp() {
        try {
            return InetAddress.getLocalHost().getHostAddress();
        } catch (Exception e) {
            return "127.0.0.1";
        }
    }

    /**
     * 获取服务器端口
     */
    private int getServerPort() {
        try {
            return ((ServletWebServerApplicationContext) applicationContext)
                    .getWebServer().getPort();
        } catch (Exception e) {
            return 3030;
        }
    }

    /**
     * 获取完整地址 (http://ip:port)
     */
    private String getServerAddress() {
        return String.format("%s:%d", getServerIp(), getServerPort());
    }
}